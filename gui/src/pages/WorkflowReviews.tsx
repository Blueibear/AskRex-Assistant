import React, { useEffect, useRef, useState } from 'react'
import { Button } from '../components/ui/Button'
import { Card } from '../components/ui/Card'
import { Input } from '../components/ui/Input'
import type { WorkflowLightRun, WorkflowLightSchedule, WorkflowReviewDecision, WorkflowReviewPage } from '../types/ipc'

type ReviewAction = 'review' | 'run' | 'schedule'

export function WorkflowReviews({ onScheduleChange }: { onScheduleChange: () => void }): React.ReactElement {
  const [page, setPage] = useState<WorkflowReviewPage | null>(null)
  const [after, setAfter] = useState('')
  const [reload, setReload] = useState(0)
  const [loadFailed, setLoadFailed] = useState(false)
  const [approved, setApproved] = useState(false)
  const [learnedPilot, setLearnedPilot] = useState(false)
  const [learnedRequest, setLearnedRequest] = useState('')
  const [runningLearned, setRunningLearned] = useState(false)
  const [confirming, setConfirming] = useState<{ id: string; action: ReviewAction } | null>(null)
  const pending = useRef(false)
  const [feedback, setFeedback] = useState<WorkflowLightRun | WorkflowLightSchedule | WorkflowReviewDecision | 'unconfirmed' | null>(null)
  const busy = confirming !== null || runningLearned

  useEffect(() => {
    let current = true
    void window.rex.isLearnedLightPilotEnabled().then((enabled) => {
      if (current) setLearnedPilot(enabled === true)
    }, () => {})
    return () => { current = false }
  }, [])

  useEffect(() => {
    let current = true
    setPage(null)
    setLoadFailed(false)
    void window.rex.listWorkflowReviews(after, approved).then(
      (result) => { if (current) setPage(result) },
      () => { if (current) setLoadFailed(true) }
    )
    return () => { current = false }
  }, [after, approved, reload])

  async function confirm(approvalId: string, digest: string, action: ReviewAction): Promise<void> {
    if (pending.current) return
    pending.current = true
    setConfirming({ id: approvalId, action })
    setFeedback(null)
    try {
      const request = action === 'schedule' ? window.rex.scheduleApprovedWorkflow :
        action === 'run' ? window.rex.runApprovedWorkflow : window.rex.confirmWorkflowReview
      const result = await request(approvalId, digest)
      if (result === 'cancelled') return
      setFeedback(result)
      if (action === 'schedule') onScheduleChange()
    } catch {
      setFeedback(action === 'schedule' ? 'schedule_unknown' : action === 'run' ? 'unknown' : 'unconfirmed')
      if (action === 'schedule') onScheduleChange()
    } finally {
      pending.current = false
      setConfirming(null)
    }
    setAfter('')
    setReload((value) => value + 1)
  }

  async function runLearned(): Promise<void> {
    const query = learnedRequest.trim()
    if (!learnedPilot || !query || pending.current) return
    pending.current = true
    setRunningLearned(true)
    setFeedback(null)
    try {
      const result = await window.rex.runLearnedLight(query)
      if (result !== 'cancelled') setFeedback(result)
    } catch {
      setFeedback('unknown')
    } finally {
      pending.current = false
      setRunningLearned(false)
    }
  }

  return (
    <Card header={approved ? 'Approved workflow steps' : 'Pending workflow reviews'}>
      <Button type="button" size="sm" disabled={busy} onClick={() => {
        setPage(null)
        setAfter('')
        setFeedback(null)
        setApproved(!approved)
      }}>
        {approved ? 'Show pending reviews' : 'Show approved steps'}
      </Button>
      {!page && !loadFailed && <p role="status" className="text-sm text-text-secondary">Loading reviews...</p>}
      {loadFailed && (
        <div className="space-y-2">
          <p role="alert" className="text-sm text-danger">Could not load reviews.</p>
          <Button type="button" size="sm" onClick={() => setReload((value) => value + 1)}>Retry</Button>
        </div>
      )}
      {page?.reviews.length === 0 && <p className="text-sm text-text-secondary">
        {approved ? 'No approved steps on this page.' : 'No pending reviews on this page.'}
      </p>}
      {!!page?.reviews.length && (
        <ul className="divide-y divide-border">
          {page.reviews.map(({ approvalId, digest, title, description }) => (
            <li key={approvalId} className="flex flex-wrap items-center justify-between gap-2 py-2">
              <div className="min-w-0">
                <p className="break-words text-sm font-medium text-text-primary">{title}</p>
                <p className="break-all text-sm text-text-secondary">{description}</p>
              </div>
              <div className="flex flex-wrap gap-2">
                <Button type="button" size="sm" disabled={busy}
                  loading={confirming?.id === approvalId && confirming.action !== 'schedule'}
                  aria-label={`${approved ? 'Run' : 'Review'} ${title}: ${description}`}
                  onClick={() => void confirm(approvalId, digest, approved ? 'run' : 'review')}>
                  {approved ? 'Run once' : 'Review step'}
                </Button>
                {approved && <Button type="button" size="sm" disabled={busy}
                  loading={confirming?.id === approvalId && confirming.action === 'schedule'}
                  aria-label={`Schedule hourly ${title}: ${description}`}
                  onClick={() => void confirm(approvalId, digest, 'schedule')}>
                  Schedule hourly
                </Button>}
              </div>
            </li>
          ))}
        </ul>
      )}
      {(after || page?.next) && (
        <div className="mt-2 flex gap-2">
          {after && <Button type="button" size="sm" disabled={busy} onClick={() => setAfter('')}>First page</Button>}
          {page?.next && <Button type="button" size="sm" disabled={busy} onClick={() => setAfter(page.next ?? '')}>Next page</Button>}
        </div>
      )}
      {learnedPilot && approved && (
        <form className="mt-3 flex flex-wrap items-end gap-2" onSubmit={(event) => { event.preventDefault(); void runLearned() }}>
          <Input id="learned-light-request" label="Learned light step" value={learnedRequest}
            maxLength={160} disabled={busy} placeholder="Turn on light.desk" autoComplete="off"
            onChange={(event) => setLearnedRequest(event.target.value)} />
          <Button type="submit" size="sm" disabled={busy || !learnedRequest.trim()} loading={runningLearned}>
            Review learned step
          </Button>
        </form>
      )}
      {feedback === 'approved' && <p role="status" className="mt-2 text-sm text-text-secondary">Step approved. The draft is unscheduled.</p>}
      {feedback === 'denied' && <p role="status" className="mt-2 text-sm text-text-secondary">Step denied. The draft is unscheduled.</p>}
      {feedback === 'unconfirmed' && <p role="alert" className="mt-2 text-sm text-danger">Could not confirm the decision.</p>}
      {(feedback === 'verified' || feedback === 'learning_pending' || feedback === 'learning_unknown') && (
        <p role="status" className="mt-2 text-sm text-text-secondary">
          The requested light state was verified.
          {feedback === 'learning_pending' && ' Review the private procedure under Memories, then Learned Procedures.'}
          {feedback === 'learning_unknown' && ' Rex could not confirm the procedure was saved. Check Learned Procedures in Memories.'}
        </p>
      )}
      {feedback === 'not_run' && <p role="status" className="mt-2 text-sm text-text-secondary">The step did not run.</p>}
      {feedback === 'schedule_conflict' && <p role="status" className="mt-2 text-sm text-text-secondary">
        Remove the hourly schedule before using Run once.
      </p>}
      {feedback === 'scheduled' && <p role="status" className="mt-2 text-sm text-text-secondary">Hourly schedule saved.</p>}
      {feedback === 'schedule_unknown' && <p role="alert" className="mt-2 text-sm text-danger">Could not confirm the schedule. Refresh Tasks to check.</p>}
      {(feedback === 'attempted_unverified' || feedback === 'unknown') && (
        <p role="alert" className="mt-2 text-sm text-danger">
          {feedback === 'attempted_unverified' ? 'Rex attempted the step but could not verify the light state.' : 'Rex could not confirm the outcome.'}
          {' '}Check the light.
        </p>
      )}
    </Card>
  )
}
