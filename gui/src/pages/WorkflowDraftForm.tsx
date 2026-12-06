import React, { useRef, useState } from 'react'
import { Button } from '../components/ui/Button'
import { Card } from '../components/ui/Card'
import { Input } from '../components/ui/Input'
import { Textarea } from '../components/ui/Textarea'
import type { WorkflowStepPreview } from '../types/ipc'

export function WorkflowDraftForm({ onReviewRequested }: { onReviewRequested: () => void }): React.ReactElement {
  const [title, setTitle] = useState('')
  const [step, setStep] = useState('')
  const [kind, setKind] = useState<'note' | 'on' | 'off'>('note')
  const [entityId, setEntityId] = useState('')
  const [preview, setPreview] = useState<WorkflowStepPreview | null>(null)
  const [saving, setSaving] = useState(false)
  const [status, setStatus] = useState<'saved' | 'unconfirmed' | null>(null)
  const [reviewStatus, setReviewStatus] = useState<'requesting' | 'pending' | 'unconfirmed' | null>(null)
  const pending = useRef(false)
  const canSave = !!title.trim() && (kind === 'note'
    ? !!step.trim()
    : entityId === entityId.trim() && /^light\.[a-z0-9_]{1,122}$/.test(entityId))

  async function save(event: React.FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault()
    if (pending.current || !canSave) return
    pending.current = true
    setSaving(true)
    setStatus(null)
    try {
      if (kind === 'note') {
        await window.rex.saveWorkflowDraft(title, step)
        setPreview(null)
      } else {
        setPreview(await window.rex.saveLightPowerDraft(title, entityId, kind))
      }
      setReviewStatus(null)
      setStatus('saved')
      setTitle('')
      setStep('')
      setEntityId('')
    } catch {
      setStatus('unconfirmed')
    } finally {
      pending.current = false
      setSaving(false)
    }
  }

  async function requestReview(): Promise<void> {
    if (pending.current || !preview || reviewStatus === 'pending') return
    pending.current = true
    setReviewStatus('requesting')
    try {
      await window.rex.requestWorkflowReview(preview.workflowId, preview.stepId, preview.digest)
      setReviewStatus('pending')
      onReviewRequested()
    } catch {
      setReviewStatus('unconfirmed')
    } finally {
      pending.current = false
    }
  }

  const busy = saving || reviewStatus === 'requesting'
  return (
    <Card header="Workflow draft">
      <form className="space-y-3" onSubmit={(event) => void save(event)}>
        <Input label="Draft title" value={title} maxLength={256} required disabled={busy}
          onChange={(event) => { setTitle(event.target.value); setStatus(null) }} />
        <label className="block text-sm text-text-primary">
          Step type
          <select className="mt-1 block w-full rounded-md border border-border bg-surface-raised px-3 py-2"
            value={kind} disabled={busy} onChange={(event) => {
              const next = event.target.value
              if (next === 'note' || next === 'on' || next === 'off') setKind(next)
              setStatus(null)
            }}>
            <option value="note">Planning note</option>
            <option value="on">Turn on a light</option>
            <option value="off">Turn off a light</option>
          </select>
        </label>
        {kind === 'note' ? (
          <Textarea label="Planned step" value={step} maxLength={2000} required disabled={busy}
            onChange={(event) => { setStep(event.target.value); setStatus(null) }} />
        ) : (
          <Input label="Home Assistant light entity ID" placeholder="light.example"
            value={entityId} maxLength={128} required disabled={busy}
            onChange={(event) => { setEntityId(event.target.value); setStatus(null) }} />
        )}
        <Button type="submit" loading={saving} disabled={busy || !canSave}>
          Save as draft
        </Button>
        {status === 'saved' && <p role="status" className="text-sm text-text-secondary">Draft saved. It has no schedule.</p>}
        {status === 'unconfirmed' && <p role="alert" className="text-sm text-danger">Could not confirm that the draft was saved.</p>}
      </form>
      {preview && (
        <section className="mt-4 space-y-2" aria-label="Saved workflow step">
          <p className="text-sm font-medium text-text-primary">{preview.title}</p>
          <p className="break-all text-sm text-text-secondary">{preview.description}</p>
          <Button type="button" onClick={() => void requestReview()}
            loading={reviewStatus === 'requesting'} disabled={busy || reviewStatus === 'pending'}>
            Request review
          </Button>
          {reviewStatus === 'pending' && <p role="status" className="text-sm text-text-secondary">Review requested. See Pending workflow reviews.</p>}
          {reviewStatus === 'unconfirmed' && <p role="alert" className="text-sm text-danger">Could not confirm the review request.</p>}
        </section>
      )}
    </Card>
  )
}
