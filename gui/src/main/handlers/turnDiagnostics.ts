import { createHash, randomBytes } from 'node:crypto'
import { lstat, open, readFile, rename, rm } from 'node:fs/promises'
import { basename, dirname, extname, isAbsolute, join } from 'node:path'
import type { TurnDiagnosticEvent, TurnDiagnosticTrace } from '../../types/ipc'

/**
 * Strict projection and reviewed export of one turn diagnostic from Rex Core.
 *
 * Core builds the preview from its opt-in, content-free flight recorder for the
 * authenticated owner only, and its fixed allowlists are what keep private values out.
 * This module never interprets the trace. As defence in depth it refuses any reply
 * outside the documented shape: unknown fields, values that are not short codes,
 * sentences with control characters, and anything over the stated bounds. It does
 * not repeat Core's vocabulary, so a short code-like value Core emitted would pass.
 * The shared vectors in tests/fixtures/flight_preview_vectors.json tie both sides.
 */

export const FLIGHT_SCHEMA = 'askrex.flight_recorder.v1'
export const EXPORT_KIND = 'askrex.turn_diagnostic_export'
const MAX_EVENTS = 64
// Core removes repeated fact sentences, so its fixed vocabulary stays well under this.
const MAX_FACTS = 48
const MAX_EVIDENCE = 4
const MAX_SENTENCE = 320
const CODE = /^[a-z][a-z0-9_]{0,39}$/
const DETAIL_KEY = /^[a-z][a-z_]{0,31}$/
const DETAIL_VALUE = /^[A-Za-z][A-Za-z0-9_]{0,63}$/
const UNSAFE_TEXT = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u

export interface CoreTurnPreview {
  enabled: boolean
  trace: TurnDiagnosticTrace | null
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value)

const hasExactly = (value: Record<string, unknown>, required: string[], optional: string[] = []): boolean =>
  required.every((key) => Object.prototype.hasOwnProperty.call(value, key)) &&
  Object.keys(value).every((key) => required.includes(key) || optional.includes(key))

const isCount = (value: unknown, max: number): value is number =>
  typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= max

const isMilliseconds = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 86_400_000

const isSentenceList = (value: unknown, max: number): value is string[] =>
  Array.isArray(value) && value.length <= max && value.every((item) =>
    typeof item === 'string' && item.length > 0 && item.length <= MAX_SENTENCE && !UNSAFE_TEXT.test(item))

function projectEvent(value: unknown): TurnDiagnosticEvent | undefined {
  if (!isRecord(value) || !hasExactly(value, ['origin', 'name', 'offset_ms', 'details'], ['duration_ms'])) return
  const { origin, name, offset_ms: offset, duration_ms: duration, details } = value
  if ((origin !== 'turn' && origin !== 'voice' && origin !== 'verification' && origin !== 'resource') ||
    typeof name !== 'string' || !CODE.test(name) || !isMilliseconds(offset) ||
    (duration !== undefined && !isMilliseconds(duration)) || !isRecord(details)) return
  const entries = Object.entries(details)
  if (entries.length > 4 || !entries.every(([key, item]) =>
    DETAIL_KEY.test(key) && typeof item === 'string' && DETAIL_VALUE.test(item))) return
  return {
    origin, name, offsetMs: offset, durationMs: duration ?? null,
    details: Object.fromEntries(entries) as Record<string, string>
  }
}

function projectTrace(value: unknown): TurnDiagnosticTrace | undefined {
  const fields = ['trace_id', 'source', 'outcome', 'turns', 'truncated', 'dropped_details', 'events', 'explanation']
  if (!isRecord(value) || !hasExactly(value, fields)) return
  const { source, outcome, turns, truncated, dropped_details: dropped, events, explanation } = value
  if (typeof value.trace_id !== 'string' || !/^[0-9a-f]{8,32}$/.test(value.trace_id) ||
    (source !== null && (typeof source !== 'string' || !CODE.test(source))) ||
    typeof outcome !== 'string' || !CODE.test(outcome) || outcome === 'open' ||
    !isCount(turns, 10_000) || typeof truncated !== 'boolean' || !isCount(dropped, 1_000_000) ||
    !Array.isArray(events) || events.length > MAX_EVENTS || !isRecord(explanation) ||
    !hasExactly(explanation, ['failing_stage', 'facts', 'next_evidence', 'complete_timeline'])) return
  const { failing_stage: stage, facts, next_evidence: evidence, complete_timeline: complete } = explanation
  if ((stage !== null && (typeof stage !== 'string' || !CODE.test(stage))) ||
    !isSentenceList(facts, MAX_FACTS) || !isSentenceList(evidence, MAX_EVIDENCE) ||
    typeof complete !== 'boolean' || complete === truncated) return
  const projected = events.map(projectEvent)
  if (projected.some((event) => !event)) return
  return {
    source, outcome, turns, truncated, droppedDetails: dropped,
    events: projected as TurnDiagnosticEvent[],
    failingStage: stage, facts, nextEvidence: evidence, completeTimeline: complete
  }
}

/** Accept only the documented Core preview: the schema, a flag and at most one trace. */
export function projectCorePreview(value: unknown): CoreTurnPreview | undefined {
  if (!isRecord(value) || !hasExactly(value, ['schema', 'enabled', 'traces'])) return
  const { schema, enabled, traces } = value
  if (schema !== FLIGHT_SCHEMA || typeof enabled !== 'boolean' || !Array.isArray(traces) ||
    traces.length > 1 || (!enabled && traces.length > 0)) return
  if (traces.length === 0) return { enabled, trace: null }
  const trace = projectTrace(traces[0])
  return trace ? { enabled, trace } : undefined
}

/** The exact bytes a reviewed export writes, rebuilt only from projected fields. */
export function exportDocument(trace: TurnDiagnosticTrace, exportedAt: Date): string {
  const document = {
    schema: FLIGHT_SCHEMA,
    kind: EXPORT_KIND,
    exported_at: exportedAt.toISOString(),
    note: 'Content-free turn diagnostic. It holds stage names, timings and outcome codes only.',
    trace: {
      source: trace.source,
      outcome: trace.outcome,
      turns: trace.turns,
      truncated: trace.truncated,
      dropped_details: trace.droppedDetails,
      events: trace.events.map((event) => ({
        origin: event.origin,
        name: event.name,
        offset_ms: event.offsetMs,
        ...(event.durationMs === null ? {} : { duration_ms: event.durationMs }),
        details: event.details
      })),
      explanation: {
        failing_stage: trace.failingStage,
        facts: trace.facts,
        next_evidence: trace.nextEvidence,
        complete_timeline: trace.completeTimeline
      }
    }
  }
  return JSON.stringify(document, null, 2) + '\n'
}

export type WriteOutcome = { status: 'saved'; fileName: string; sha256: string } | { status: 'unverified' }

/**
 * Write the document beside the chosen file, then replace it and read it back.
 * Refuses a target that is a link, a folder or another special file.
 */
export async function writeVerified(target: string, content: string): Promise<WriteOutcome | undefined> {
  if (!isAbsolute(target) || extname(target).toLowerCase() !== '.json') return
  try {
    const existing = await lstat(target)
    if (!existing.isFile() || existing.isSymbolicLink()) return
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') return
  }
  const bytes = Buffer.from(content, 'utf8')
  const expected = createHash('sha256').update(bytes).digest('hex')
  const temporary = join(dirname(target), `.${basename(target)}.${randomBytes(6).toString('hex')}.tmp`)
  try {
    const handle = await open(temporary, 'wx', 0o600)
    try {
      await handle.writeFile(bytes)
      await handle.sync()
    } finally {
      await handle.close()
    }
    await rename(temporary, target)
  } catch {
    await rm(temporary, { force: true }).catch(() => undefined)
    return
  }
  try {
    const readback = await readFile(target)
    const actual = createHash('sha256').update(readback).digest('hex')
    if (actual === expected) return { status: 'saved', fileName: basename(target), sha256: actual }
  } catch {
    // A failed readback is reported as unverified, never as saved.
  }
  return { status: 'unverified' }
}
