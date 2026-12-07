import React, { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { CHATGPT_PLAN_REVIEW_LIMIT } from '../../types/ipc'
import type { ChatGptPlanAction, ChatGptPlanResult, ChatGptPlanStatus } from '../../types/ipc'

const messages: Record<ChatGptPlanStatus, string> = {
  connected: 'ChatGPT plan permission is saved for the selected account.',
  permission_required: 'ChatGPT sign-in completed. To use your plan, grant plan permission when you sign in again.',
  cancelled: 'ChatGPT sign-in was cancelled.',
  declined: 'ChatGPT authorization was declined. You can try again from AskRex.',
  timed_out: 'ChatGPT sign-in timed out. Start a new sign-in from AskRex.',
  busy: 'AskRex is already working on your ChatGPT connection. Try again shortly.',
  failed: 'AskRex could not confirm the ChatGPT connection. Try again.',
  signed_out: 'No active ChatGPT session for this selection.',
  expired: 'Your saved ChatGPT session needs renewal.',
  revocation_unconfirmed: 'Signed out in AskRex. ChatGPT could not confirm revocation. You can disconnect AskRex in ChatGPT Settings.',
  catalog_ready: 'Available models loaded for the selected account.',
  model_saved: 'Model preference saved for this ChatGPT account.',
  model_unavailable: 'That model is no longer available for this account. Reload the model list.',
  reviewed_locally: 'Review complete. Your message stayed on this device.',
  review_incomplete: 'Review did not complete. Check your selected account and model before trying again.',
  submission_unavailable: 'AskRex could not verify included usage for this account.',
  completed: 'ChatGPT replied.'
}

export function ChatGptPlanConnection(): React.ReactElement {
  const [connection, setConnection] = useState<ChatGptPlanResult>()
  const [result, setResult] = useState<string>()
  const [catalog, setCatalog] = useState<ChatGptPlanResult>()
  const [running, setRunning] = useState<ChatGptPlanAction>()
  const [draft, setDraft] = useState('')
  const [reply, setReply] = useState<string>()
  const [composerVisit, setComposerVisit] = useState(0)
  const pending = useRef<{ id: string; action: ChatGptPlanAction } | undefined>(undefined)
  const draftText = useRef('')
  const currentComposerVisit = useRef(0)
  const mounted = useRef(false)
  const catalogRequested = useRef(false)

  const retireComposer = useCallback((): void => {
    currentComposerVisit.current += 1
    setComposerVisit(currentComposerVisit.current)
    draftText.current = ''
    setDraft('')
    setReply(undefined)
  }, [])

  const request = useCallback(async (action: ChatGptPlanAction, accountId?: string, modelSlug?: string, text?: string): Promise<void> => {
    if (!mounted.current || document.hidden || pending.current) return
    const requestId = crypto.randomUUID()
    pending.current = { id: requestId, action }
    setResult(undefined)
    setReply(undefined)
    setRunning(action)
    if (action !== 'choose_model' && action !== 'review_text' && action !== 'submit_text') setCatalog(undefined)
    if (action === 'select' || action === 'connect' || action === 'add' ||
      action === 'sign_out' || action === 'choose_model') {
      retireComposer()
    }
    try {
      const outcome = await window.rex.chatGptPlan(action, requestId, accountId, modelSlug, text)
      if (pending.current?.id !== requestId) return
      if ((action === 'submit_text' || action === 'review_text') && document.hidden) return
      if (action === 'submit_text') {
        if (outcome.status === 'completed' && outcome.reply?.trim()) {
          setReply(outcome.reply)
          setResult(messages.completed)
        } else {
          setResult(outcome.status === 'cancelled' ? 'The ChatGPT Plan request was cancelled.'
            : outcome.status === 'submission_unavailable' ? messages.submission_unavailable
              : 'AskRex could not confirm a ChatGPT Plan reply.')
        }
        return
      }
      if (action === 'review_text') {
        const status = outcome.status === 'failed' ? 'review_incomplete' : outcome.status
        setResult(status === 'cancelled'
          ? 'Local review cancelled. Your message stayed on this device.'
          : messages[status])
        return
      }
      if (action === 'catalog' || action === 'choose_model') {
        setCatalog(outcome.models ? outcome : undefined)
        setResult(outcome.status === 'failed'
          ? 'AskRex could not confirm available models for this account. Reload the model list.'
          : messages[outcome.status])
        return
      }
      const changed = outcome.status === 'connected' || outcome.status === 'permission_required' ||
        outcome.status === 'signed_out' || outcome.status === 'revocation_unconfirmed'
      const view = changed && (action === 'connect' || action === 'add' || action === 'sign_out')
        ? await window.rex.chatGptPlan('status', requestId) : outcome
      if (pending.current?.id !== requestId) return
      if (view.accounts) setConnection(view)
      else if (action === 'status' || action === 'select' || changed) setConnection(undefined)
      if (action === 'add' && changed) {
        setResult(outcome.status === 'connected'
          ? 'Account saved. Choose it in the account list to switch.'
          : 'Account saved. Select it and sign in again to grant plan permission.')
      } else {
        setResult(messages[outcome.status])
      }
      if (view.status === 'connected' && view.selected && catalogRequested.current && action === 'select') {
        setRunning('catalog')
        const accountCatalog = await window.rex.chatGptPlan('catalog', requestId, view.selected)
        if (pending.current?.id !== requestId) return
        setCatalog(accountCatalog.models ? accountCatalog : undefined)
        if (accountCatalog.status === 'failed') setResult('AskRex could not load the available models. Try again.')
      }
    } catch {
      if (pending.current?.id === requestId) setResult(action === 'submit_text'
        ? 'AskRex could not confirm a ChatGPT Plan reply.' : messages.failed)
    } finally {
      if (pending.current?.id === requestId) {
        pending.current = undefined
        setRunning(undefined)
      }
    }
  }, [retireComposer])

  useLayoutEffect(() => {
    mounted.current = true
    const statusCheck = setTimeout(() => void request('status'), 0)
    const retireHiddenText = (): void => {
      if (!document.hidden) return
      retireComposer()
      const work = pending.current
      if (work?.action === 'review_text' || work?.action === 'submit_text') {
        pending.current = undefined
        setResult(undefined)
        setRunning(undefined)
        void window.rex.cancelChatGptPlan(work.id).catch(() => {})
      }
    }
    document.addEventListener('visibilitychange', retireHiddenText)
    return () => {
      mounted.current = false
      clearTimeout(statusCheck)
      document.removeEventListener('visibilitychange', retireHiddenText)
      const requestId = pending.current?.id
      pending.current = undefined
      if (requestId) void window.rex.cancelChatGptPlan(requestId).catch(() => {})
    }
  }, [request, retireComposer])

  function cancel(): void {
    const requestId = pending.current?.id
    if (!requestId) return
    void window.rex.cancelChatGptPlan(requestId).catch(() => {
      if (pending.current?.id === requestId) setResult(messages.failed)
    })
  }

  const selected = connection?.selected
  const canSignOut = selected && connection.status !== 'signed_out'
  const signingIn = running === 'connect' || running === 'add'
  const models = catalog?.models
  const savedModel = catalog?.savedModel
  const modelStillAvailable = models?.some(({ slug }) => slug === savedModel)

  function canUseComposer(): boolean {
    return mounted.current && !document.hidden && !pending.current && composerVisit === currentComposerVisit.current
  }

  function requestDraft(action: 'review_text' | 'submit_text'): void {
    if (canUseComposer() && selected && savedModel && modelStillAvailable && !running &&
      draft === draftText.current && draft.trim()) {
      void request(action, selected, savedModel, draft)
    }
  }

  return (
    <div className="mb-5">
      <h3 className="text-sm font-medium text-text-primary">ChatGPT subscription</h3>
      <p className="mt-1 text-xs text-text-secondary">
        Connect your ChatGPT account in your browser to grant AskRex access to your plan.
      </p>
      {!!connection?.accounts?.length && (
        <label className="mt-2 block text-sm text-text-primary">
          ChatGPT account
          <select
            className="mt-1 block w-full rounded-lg border border-border bg-surface-raised px-3 py-2"
            value={selected ?? ''}
            disabled={!!running}
            onChange={(event) => void request('select', event.target.value)}
          >
            {connection.accounts.map(({ id, label }) => (
              <option key={id} value={id}>{label} ({id.slice(0, 8)})</option>
            ))}
          </select>
        </label>
      )}
      <div className="mt-2 flex flex-wrap items-center gap-3">
        <button
          type="button"
          data-oai-siwc-button=""
          className="rounded-lg border border-border bg-surface-raised px-3 py-2 text-sm font-medium text-text-primary hover:border-accent/60 disabled:opacity-50"
          onClick={() => void request('connect', selected ?? undefined)}
          disabled={!!running}
        >
          Continue with ChatGPT
        </button>
        {selected && (connection.accounts?.length ?? 0) < 16 && (
          <button type="button" className="text-sm text-accent disabled:opacity-50" onClick={() => void request('add')} disabled={!!running}>
            Add another account
          </button>
        )}
        {signingIn && (
          <button type="button" className="text-sm text-accent" onClick={cancel}>
            Cancel sign-in
          </button>
        )}
        {canSignOut && !signingIn && (
          <button type="button" className="text-sm text-accent disabled:opacity-50" onClick={() => void request('sign_out', selected)} disabled={!!running}>
            Sign out of ChatGPT
          </button>
        )}
        {selected && connection.status === 'connected' && (
          <>
            <button
              type="button"
              className="text-sm text-accent disabled:opacity-50"
              onClick={() => { catalogRequested.current = true; void request('catalog', selected) }}
              disabled={!!running}
            >
              Load available models
            </button>
            <a className="text-sm text-accent underline" href="https://chatgpt.com/settings/usage" target="_blank" rel="noopener noreferrer">
              Manage usage in ChatGPT
            </a>
          </>
        )}
      </div>
      {selected && connection.status === 'connected' && (
        <p className="mt-1.5 text-xs text-text-secondary">
          AskRex requires verified included usage and your confirmation before sending a message to ChatGPT.
        </p>
      )}
      {selected && models && (models.length > 0 ? (
        <label className="mt-2 block text-sm text-text-primary">
          Preferred ChatGPT model
          <select
            className="mt-1 block w-full rounded-lg border border-border bg-surface-raised px-3 py-2"
            value={modelStillAvailable ? savedModel ?? '' : ''}
            disabled={!!running}
            onChange={(event) => void request('choose_model', selected, event.target.value)}
          >
            <option value="" disabled>{savedModel ? 'Saved model unavailable. Choose another.' : 'Choose a model'}</option>
            {models.map(({ slug, name }) => <option key={slug} value={slug}>{name}</option>)}
          </select>
        </label>
      ) : <p className="mt-2 text-sm text-text-secondary">No models are listed for this account.</p>)}
      {selected && savedModel && modelStillAvailable && connection.status === 'connected' && (
        <form className="mt-3" onSubmit={(event) => {
          event.preventDefault()
          requestDraft('review_text')
        }}>
          <label className="block text-sm text-text-primary">
            Draft message for ChatGPT Plan
            <textarea
              className="mt-1 block w-full rounded-lg border border-border bg-surface-raised px-3 py-2"
              rows={3}
              value={draft}
              maxLength={CHATGPT_PLAN_REVIEW_LIMIT}
              disabled={!!running}
              onChange={(event) => {
                if (!canUseComposer()) return
                draftText.current = event.target.value
                setDraft(event.target.value)
                setReply(undefined)
                setResult(undefined)
              }}
            />
          </label>
          <button type="submit" className="mt-2 text-sm text-accent disabled:opacity-50"
            disabled={!!running || !draft.trim()}>
            Review message locally
          </button>
          <button type="button" className="ml-3 mt-2 text-sm text-accent disabled:opacity-50"
            disabled={!!running || !draft.trim()}
            onClick={() => requestDraft('submit_text')}>
            Check included usage
          </button>
          {running === 'submit_text' && <button type="button" className="ml-3 mt-2 text-sm text-accent" onClick={cancel}>
            Cancel request
          </button>}
        </form>
      )}
      <p className="mt-1.5 text-xs text-text-secondary" role="status">
        {result ?? (signingIn ? 'Continue in your browser.'
          : running === 'sign_out' ? 'Signing out...' : running === 'catalog' ? 'Loading available models...'
            : running === 'choose_model' ? 'Confirming model availability...'
              : running === 'review_text' ? 'Preparing local review...'
                : running === 'submit_text' ? 'Checking included usage and waiting for the request to finish...'
            : running ? 'Checking connection...' : connection ? messages[connection.status] : '')}
      </p>
      {reply && <section aria-label="ChatGPT reply" className="mt-3 whitespace-pre-wrap break-words text-sm text-text-primary">
        {reply}
      </section>}
    </div>
  )
}
