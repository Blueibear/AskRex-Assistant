"""Content-free, in-memory flight recorder for assistant turns (innovation C4).

Off unless the process owner installs a recorder, which Rex does only when the
``innovations.flight_recorder`` setting is true. It keeps a bounded, short-lived
timeline of event kinds, stage names, offsets, durations and outcome classes so an
operator can see which stage a failed turn reached. It never stores user IDs, turn
IDs, conversation IDs, prompts, transcripts, replies, tool arguments, model names or
exception messages. Only exact, predefined event detail values are copied. Even a
short token or a plausible exception class name can contain private data.

The recorder explains observed facts. It never guesses a root cause. A recorder
failure is contained: every public entry point swallows its own errors, so turns and
voice interactions behave exactly as they would without it.
"""

from __future__ import annotations

import asyncio
import contextvars
import hmac
import logging
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Lock
from types import MappingProxyType
from typing import Any

from rex.identity import validate_user_id
from rex.runtime.events import TERMINAL_EVENT_KINDS, EventKind, EventObserver, TurnEvent
from rex.runtime.turn import IdentityResolution, TurnContext, TurnScope, TurnSource

logger = logging.getLogger(__name__)

EXPORT_SCHEMA = "askrex.flight_recorder.v1"

DEFAULT_MAX_TRACES = 32
DEFAULT_MAX_OPEN_TRACES = 16
DEFAULT_MAX_EVENTS_PER_TRACE = 64
DEFAULT_RETENTION_SECONDS = 900.0

_SAFE_DETAILS: dict[EventKind, dict[str, frozenset[str]]] = {
    EventKind.ACTION_PROGRESS: {"status": frozenset({"returned", "started"})},
    EventKind.MODEL_PROGRESS: {"status": frozenset({"returned", "started"})},
    EventKind.RESPONSE_PROGRESS: {
        "stage": frozenset({"response_builder"}),
        "status": frozenset({"completed", "evidence_unavailable"}),
    },
    EventKind.CANCELLED: {"reason": frozenset({"caller_cancelled", "task_cancelled"})},
    EventKind.FAILED: {
        "exception_type": frozenset({"ConnectionError", "PermissionError", "TimeoutError"}),
    },
}

# Voice and pipeline stages the voice loop reports through record_stage().
VOICE_STAGES = frozenset(
    {
        "wake",
        "capture",
        "stt",
        "followup_stt",
        "identity",
        "llm",
        "llm_tts_streaming",
        "tts",
        "playback",
        "audio_device",
        "voice_loop",
        "clarification_followup_llm",
        "clarification_followup_tts",
    }
)
# Stages whose failure Rex works around; they are recorded but do not fail the trace.
NON_FATAL_STAGES = frozenset({"identity"})
STAGE_OUTCOMES = frozenset({"started", "completed", "failed", "timeout", "cancelled", "empty"})

# Where a TurnEvent kind sits in the canonical pipeline.
_KIND_STAGE = {
    EventKind.TURN_STARTED: "turn",
    EventKind.CONTEXT_PROGRESS: "context",
    EventKind.ROUTE_PROGRESS: "routing",
    EventKind.CAPABILITY_PROGRESS: "capability",
    EventKind.ACTION_PROGRESS: "tool_dispatch",
    EventKind.MODEL_PROGRESS: "model",
    EventKind.RESPONSE_PROGRESS: "response",
}

_NEXT_EVIDENCE = {
    "stt": "Check the speech-to-text engine status and the microphone capture level for this time.",
    "followup_stt": "Check the speech-to-text engine status and the microphone capture level for this time.",
    "capture": "Check the selected microphone and its capture level.",
    "audio_device": "Check that the selected audio device is connected and not in use by another app.",
    "llm": "Check the configured model provider's health and recent error logs for this time.",
    "llm_tts_streaming": "Check both the model provider's health and the speech output engine for this time.",
    "model": "Check the configured model provider's health and recent error logs for this time.",
    "routing": "Check the model routing configuration and provider availability.",
    "tts": "Check the speech output engine status and the selected output device.",
    "clarification_followup_llm": "Check the configured model provider's health and recent error logs for this time.",
    "clarification_followup_tts": "Check the speech output engine status and the selected output device.",
    "playback": "Check the selected output device and its volume.",
    "tool_dispatch": "Check the action or integration's own status and audit record for this time.",
    "independent_verification": "Check the integration's independent readback for this action.",
    "warm_lease": "Check free memory and GPU memory, and whether another voice or model task was using the same local engine at this time.",
    "capability": "Check the capability's health and permissions in Settings.",
    "context": "Check memory and context service health for this time.",
    "response": "Check the response validation diagnostics for this time.",
    "response_validation": "Check the response validation diagnostics for this time.",
}


def _clean_details(event: TurnEvent) -> tuple[Mapping[str, str], int]:
    kept: dict[str, str] = {}
    for key, allowed in _SAFE_DETAILS.get(event.kind, {}).items():
        value = event.details.get(key)
        if type(value) is str and value in allowed:
            kept[key] = value
    return MappingProxyType(kept), len(event.details) - len(kept)


@dataclass(frozen=True, slots=True)
class RecordedEvent:
    """One content-free event in a trace."""

    origin: str  # "turn", "voice", "verification" or "resource"
    name: str  # an EventKind value or a fixed diagnostic stage
    offset_ms: float
    details: Mapping[str, Any]
    duration_ms: float | None = None


@dataclass(slots=True)
class _Trace:
    trace_id: str
    started_ns: int
    source: str | None = None
    owner_tag: bytes | None = None
    events: list[RecordedEvent] = field(default_factory=list)
    outcome: str = "open"
    truncated: bool = False
    dropped_details: int = 0
    turns: int = 0


@dataclass(frozen=True, slots=True)
class RecordedTrace:
    """A sealed, immutable copy of one trace."""

    trace_id: str
    source: str | None
    outcome: str
    events: tuple[RecordedEvent, ...]
    truncated: bool
    dropped_details: int
    turns: int

    @property
    def is_failure(self) -> bool:
        return self.outcome in {"failed", "cancelled", "timeout"}


_ACTIVE_VOICE_TRACE: contextvars.ContextVar[tuple[FlightRecorder, str] | None] = (
    contextvars.ContextVar("rex_flight_voice_trace", default=None)
)
_ACTIVE_TURN_TRACE: contextvars.ContextVar[tuple[FlightRecorder, object] | None] = (
    contextvars.ContextVar("rex_flight_turn_trace", default=None)
)
_VERIFICATION_FACTS = {
    "started": "An independent tool verifier started.",
    "verified": "An independent tool verifier confirmed the outcome.",
    "unverified": "An independent tool verifier did not confirm the outcome.",
    "failed": "An independent tool verifier raised an error.",
}
# How a local warm engine (speech, voice output or model) was admitted for use. Engine and
# model names are never recorded; only these fixed classes are.
_WARM_LEASE_FACTS = {
    "resident": "A local engine was already loaded in memory.",
    "loaded": "A local engine was loaded and kept in memory.",
    "transient": "A local engine was loaded for this use only because the memory budget was full.",
    "degraded": "A local engine failed to load and its fallback was used.",
    "failed": "A local engine could not be made ready for use.",
}
WARM_LEASE_ADMISSIONS = frozenset(_WARM_LEASE_FACTS)
_WARM_WAIT_FACT = "A local engine was busy with another task, so this use waited for it."


class FlightRecorder:
    """Bounded in-memory timelines keyed by ephemeral trace IDs."""

    def __init__(
        self,
        *,
        max_traces: int = DEFAULT_MAX_TRACES,
        max_open_traces: int = DEFAULT_MAX_OPEN_TRACES,
        max_events_per_trace: int = DEFAULT_MAX_EVENTS_PER_TRACE,
        retention_seconds: float = DEFAULT_RETENTION_SECONDS,
        clock: Callable[[], int] = time.monotonic_ns,
        make_trace_id: Callable[[], str] = lambda: secrets.token_hex(6),
    ) -> None:
        if max_traces < 1 or max_open_traces < 1 or max_events_per_trace < 2:
            raise ValueError("flight recorder bounds must be positive")
        if retention_seconds <= 0:
            raise ValueError("flight recorder retention must be positive")
        self._max_traces = max_traces
        self._max_open = max_open_traces
        self._max_events = max_events_per_trace
        self._retention_ns = int(retention_seconds * 1_000_000_000)
        self._clock = clock
        self._make_trace_id = make_trace_id
        self._owner_key = secrets.token_bytes(32)
        self._lock = Lock()
        self._retired = False
        # Open traces use diagnostic keys only. No user-facing turn identifiers are copied.
        self._open: OrderedDict[str, _Trace] = OrderedDict()
        self._turn_keys: dict[object, str] = {}
        # The process-private owner tag is never included in a RecordedTrace or its preview.
        self._sealed: deque[tuple[int, bytes | None, RecordedTrace]] = deque(maxlen=max_traces)

    # Recording -------------------------------------------------------------------

    def observe(self, event: TurnEvent, *, turn_key: object, context: TurnContext) -> None:
        """Record one TurnEvent. Never raises."""
        try:
            self._observe(event, turn_key, context)
        except Exception:
            logger.warning("Flight recorder dropped a turn event")

    def _observe(self, event: TurnEvent, turn_key: object, context: TurnContext) -> None:
        with self._lock:
            if self._retired:
                return
            now = self._clock()
            self._prune(now)
            key = self._turn_keys.get(turn_key)
            if key is None:
                if event.kind is not EventKind.TURN_STARTED:
                    return
                if len(self._turn_keys) >= self._max_open * self._max_events:
                    return
                voice_key = self._voice_key() if context.source is TurnSource.VOICE else None
                if voice_key is not None and voice_key in self._open:
                    key = voice_key
                else:
                    key = self._start(now, context.source.value, self._turn_owner_tag(context))
                self._turn_keys[turn_key] = key
                self._open[key].turns += 1
            trace = self._open.get(key)
            if trace is None:
                self._turn_keys.pop(turn_key, None)
                return
            details, dropped = _clean_details(event)
            trace.dropped_details += dropped
            self._append(
                trace, RecordedEvent("turn", event.kind.value, self._offset(trace, now), details)
            )
            if event.kind in TERMINAL_EVENT_KINDS:
                self._turn_keys.pop(turn_key, None)
                is_voice_interaction = key == self._voice_key()
                if event.kind is not EventKind.COMPLETED or not is_voice_interaction:
                    trace.outcome = event.kind.value
                if not is_voice_interaction:
                    self._seal(key)

    def _observe_verifier(self, turn_key: object, state: str) -> None:
        try:
            if type(state) is not str or state not in _VERIFICATION_FACTS:
                return
            with self._lock:
                now = self._clock()
                self._prune(now)
                key = self._turn_keys.get(turn_key)
                trace = self._open.get(key) if key is not None else None
                if trace is not None:
                    self._append(
                        trace,
                        RecordedEvent(
                            "verification",
                            "independent_verification",
                            self._offset(trace, now),
                            MappingProxyType({"outcome": state}),
                        ),
                    )
        except Exception:
            logger.warning("Flight recorder dropped a verification stage")

    def record_warm_lease(
        self,
        admission: str,
        *,
        waited: bool,
        duration_ms: float | None = None,
        turn_key: object | None = None,
    ) -> None:
        """Record how a local warm engine was admitted for the active turn or voice trace.

        Only the fixed admission class, whether the use waited for another holder of the
        same engine, and the elapsed time until the lease was granted are kept. Never raises.
        """
        try:
            if type(admission) is not str or admission not in WARM_LEASE_ADMISSIONS:
                return
            if type(waited) is not bool:
                return
            with self._lock:
                if self._retired:
                    return
                now = self._clock()
                self._prune(now)
                key = self._turn_keys.get(turn_key) if turn_key is not None else None
                if key is None:
                    key = self._voice_key()
                trace = self._open.get(key) if key is not None else None
                if trace is None:
                    return
                duration = None
                if isinstance(duration_ms, (int, float)) and 0 <= duration_ms < 86_400_000:
                    duration = round(float(duration_ms), 3)
                details = MappingProxyType(
                    {"admission": admission, "wait": "waited" if waited else "none"}
                )
                last = trace.events[-1] if trace.events else None
                if (
                    admission == "resident"
                    and not waited
                    and last is not None
                    and last.origin == "resource"
                    and dict(last.details) == dict(details)
                ):
                    # Voice output leases its engine per chunk; repeated uneventful reuse
                    # would only push earlier stages out of the bounded timeline.
                    return
                self._append(
                    trace,
                    RecordedEvent(
                        "resource", "warm_lease", self._offset(trace, now), details, duration
                    ),
                )
        except Exception:
            logger.warning("Flight recorder dropped a resource observation")

    @contextmanager
    def voice_interaction(self) -> Iterator[None]:
        """Group voice stages and any turns started inside them into one trace."""
        key: str | None = None
        token = _ACTIVE_VOICE_TRACE.set(None)
        try:
            with self._lock:
                if not self._retired:
                    now = self._clock()
                    self._prune(now)
                    key = self._start(now, "voice")
            if key is not None:
                _ACTIVE_VOICE_TRACE.set((self, key))
        except Exception:
            logger.warning("Flight recorder could not start a voice trace")
        try:
            yield
        except asyncio.CancelledError:
            self.record_stage("voice_loop", "cancelled")
            raise
        except Exception:
            self.record_stage("voice_loop", "failed")
            raise
        finally:
            _ACTIVE_VOICE_TRACE.reset(token)
            if key is not None:
                try:
                    with self._lock:
                        self._prune(self._clock())
                        trace = self._open.get(key)
                        if trace is not None and trace.outcome == "open":
                            trace.outcome = "empty"
                        self._seal(key)
                except Exception:
                    logger.warning("Flight recorder could not seal a voice trace")

    def record_stage(self, stage: str, outcome: str, *, duration_ms: float | None = None) -> None:
        """Record one voice stage in the current voice interaction. Never raises."""
        try:
            if stage not in VOICE_STAGES or outcome not in STAGE_OUTCOMES:
                return
            key = self._voice_key()
            if key is None:
                return
            with self._lock:
                now = self._clock()
                self._prune(now)
                trace = self._open.get(key)
                if trace is None:
                    return
                duration = None
                if isinstance(duration_ms, (int, float)) and 0 <= duration_ms < 86_400_000:
                    duration = round(float(duration_ms), 3)
                details = MappingProxyType({"outcome": outcome})
                self._append(
                    trace,
                    RecordedEvent("voice", stage, self._offset(trace, now), details, duration),
                )
                if outcome in {"failed", "timeout", "cancelled"} and stage not in NON_FATAL_STAGES:
                    trace.outcome = outcome
                elif stage == "playback" and outcome == "completed" and trace.outcome == "open":
                    trace.outcome = "completed"
        except Exception:
            logger.warning("Flight recorder dropped a voice stage")

    # Internal helpers (lock held) ---------------------------------------------

    def _voice_key(self) -> str | None:
        active = _ACTIVE_VOICE_TRACE.get()
        return active[1] if active is not None and active[0] is self else None

    def _turn_owner_tag(self, context: TurnContext) -> bytes | None:
        # Shared microphone traces already contain stages from before identification.
        if (
            context.scope is not TurnScope.USER
            or context.identity_resolution is not IdentityResolution.EXPLICIT
        ):
            return None
        if context.source is TurnSource.ELECTRON or (
            context.source is TurnSource.MOBILE and context.device_id is not None
        ):
            return self._tag(context.user_id)
        return None

    def _tag(self, owner_id: str) -> bytes:
        return hmac.digest(self._owner_key, owner_id.encode("ascii"), "sha256")

    def _start(self, now: int, source: str | None, owner_tag: bytes | None = None) -> str:
        while len(self._open) >= self._max_open:
            oldest, _ = next(iter(self._open.items()))
            self._open[oldest].truncated = True
            self._seal(oldest)
        for _ in range(4):
            key = self._make_trace_id()
            if key not in self._open and all(trace.trace_id != key for _, _, trace in self._sealed):
                self._open[key] = _Trace(
                    trace_id=key, started_ns=now, source=source, owner_tag=owner_tag
                )
                return key
        raise ValueError("flight recorder trace ID collision")

    def _offset(self, trace: _Trace, now: int) -> float:
        return round(max(0, now - trace.started_ns) / 1_000_000, 3)

    def _append(self, trace: _Trace, recorded: RecordedEvent) -> None:
        if len(trace.events) >= self._max_events:
            # Keep the beginning and the latest events so failure context survives.
            trace.truncated = True
            trace.events.pop(1)
        trace.events.append(recorded)

    def _seal(self, key: str) -> None:
        trace = self._open.pop(key, None)
        if trace is None:
            return
        self._remove_turn_keys(key)
        self._sealed.append(
            (
                trace.started_ns,
                trace.owner_tag,
                RecordedTrace(
                    trace_id=trace.trace_id,
                    source=trace.source,
                    outcome=trace.outcome,
                    events=tuple(trace.events),
                    truncated=trace.truncated,
                    dropped_details=trace.dropped_details,
                    turns=trace.turns,
                ),
            )
        )

    def _prune(self, now: int) -> None:
        horizon = now - self._retention_ns
        for key in [key for key, trace in self._open.items() if trace.started_ns <= horizon]:
            del self._open[key]
            self._remove_turn_keys(key)
        self._sealed = deque(
            (item for item in self._sealed if item[0] > horizon), maxlen=self._max_traces
        )

    def _remove_turn_keys(self, key: str) -> None:
        for turn_key in [turn for turn, value in self._turn_keys.items() if value == key]:
            del self._turn_keys[turn_key]

    # Reading --------------------------------------------------------------------

    def traces(self) -> tuple[RecordedTrace, ...]:
        """Sealed traces, oldest first, within retention."""
        with self._lock:
            self._prune(self._clock())
            return tuple(trace for _, _, trace in self._sealed)

    def preview_for_owner(
        self, owner_id: str, *, latest_only: bool = False, explain: bool = False
    ) -> dict[str, Any]:
        """Build an in-process preview for a current authenticated owner supplied by trusted code.

        With ``explain`` each trace also carries its observed-fact explanation, built only
        from the trace's own content-free events.
        """
        preview: dict[str, Any] = {"schema": EXPORT_SCHEMA, "traces": []}
        try:
            tag = self._tag(validate_user_id(owner_id))
            with self._lock:
                self._prune(self._clock())
                matches = [
                    trace
                    for _, owner_tag, trace in self._sealed
                    if owner_tag == tag and trace.outcome != "open"
                ]
            traces: list[dict[str, Any]] = []
            for trace in matches[-1:] if latest_only else matches:
                item = _trace_to_dict(trace)
                if explain:
                    explanation = explain_trace(trace)
                    item["explanation"] = {
                        key: explanation[key]
                        for key in ("failing_stage", "facts", "next_evidence", "complete_timeline")
                    }
                traces.append(item)
            preview["traces"] = traces
        except Exception:
            logger.warning("Flight recorder could not prepare an owner preview")
        return preview

    def owner_traces(self, owner_id: str) -> tuple[tuple[int, RecordedTrace], ...]:
        """One validated owner's finished traces with their monotonic start, oldest first.

        For trusted in-process readers such as the C9 friction report. Traces without a
        validated personal owner (shared microphone stages, household turns) are never
        returned, and the process-private owner tag is not exposed.
        """
        try:
            tag = self._tag(validate_user_id(owner_id))
        except ValueError:
            return ()
        with self._lock:
            self._prune(self._clock())
            return tuple(
                (started, trace)
                for started, owner_tag, trace in self._sealed
                if owner_tag == tag and trace.outcome != "open"
            )

    def last_failure(self) -> RecordedTrace | None:
        for trace in reversed(self.traces()):
            if trace.is_failure:
                return trace
        return None

    def clear(self) -> None:
        with self._lock:
            self._clear()

    def _clear(self) -> None:
        self._open.clear()
        self._turn_keys.clear()
        self._sealed.clear()

    def retire(self) -> None:
        with self._lock:
            self._retired = True
            self._clear()

    def export(self) -> dict[str, Any]:
        """Return process-wide diagnostics for internal use only."""
        return {
            "schema": EXPORT_SCHEMA,
            "traces": [_trace_to_dict(trace) for trace in self.traces()],
        }


def _trace_to_dict(trace: RecordedTrace) -> dict[str, Any]:
    return {
        "trace_id": trace.trace_id,
        "source": trace.source,
        "outcome": trace.outcome,
        "turns": trace.turns,
        "truncated": trace.truncated,
        "dropped_details": trace.dropped_details,
        "events": [
            {
                "origin": event.origin,
                "name": event.name,
                "offset_ms": event.offset_ms,
                **({"duration_ms": event.duration_ms} if event.duration_ms is not None else {}),
                "details": dict(event.details),
            }
            for event in trace.events
        ],
    }


def _stage_of(event: RecordedEvent) -> str:
    if event.origin != "turn":
        return event.name
    if event.details.get("stage") == "response_builder":
        return "response_validation"
    return _KIND_STAGE.get(EventKind(event.name), event.name)


def explain_trace(trace: RecordedTrace) -> dict[str, Any]:
    """Observed facts about one trace and what evidence would narrow the cause.

    The failing stage is the last stage the timeline shows before the failure. It is
    where the failure was observed, not a claim about why it happened.
    """
    facts: list[str] = []
    failing_stage: str | None = None
    terminal: RecordedEvent | None = None
    turn_completed = False
    for event in trace.events:
        if event.origin == "resource":
            admission = event.details.get("admission")
            if not isinstance(admission, str) or admission not in _WARM_LEASE_FACTS:
                continue
            facts.append(_WARM_LEASE_FACTS[admission])
            if event.details.get("wait") == "waited":
                facts.append(_WARM_WAIT_FACT)
            if admission != "failed":
                # Admission is context for later stages, not where a failure was observed.
                continue
        if event.origin == "verification":
            outcome = event.details.get("outcome")
            if not isinstance(outcome, str) or outcome not in _VERIFICATION_FACTS:
                continue
            facts.append(_VERIFICATION_FACTS[outcome])
        if event.origin == "voice" and event.name in NON_FATAL_STAGES:
            facts.append(f"The {event.name} stage reported {event.details.get('outcome')}.")
            continue
        if event.origin == "voice" and event.details.get("outcome") in {
            "failed",
            "timeout",
            "cancelled",
        }:
            failing_stage = event.name
            terminal = event
            break
        if event.origin == "turn" and (
            event.name == "failed" or (event.name == "cancelled" and trace.outcome != "timeout")
        ):
            terminal = event
            break
        if event.origin == "turn" and event.name == EventKind.COMPLETED.value:
            turn_completed = True
        if event.origin == "voice" or event.name not in {
            EventKind.TURN_STARTED.value,
            EventKind.COMPLETED.value,
            EventKind.CANCELLED.value,
        }:
            failing_stage = _stage_of(event)
    if terminal is None:
        if trace.outcome in {"completed", "empty"}:
            return {
                "trace_id": trace.trace_id,
                "outcome": trace.outcome,
                "failing_stage": None,
                "facts": list(
                    dict.fromkeys(
                        [*facts, f"The {trace.source or 'turn'} trace ended {trace.outcome}."]
                    )
                ),
                "next_evidence": [],
                "complete_timeline": not trace.truncated,
            }
        facts.append("No failing event was recorded in the retained timeline.")
    else:
        stage = failing_stage or "turn"
        if terminal.origin == "voice":
            facts.append(f"The {stage} stage reported {terminal.details.get('outcome')}.")
        else:
            facts.append(f"The turn ended {terminal.name} after the {stage} stage.")
            exception_type = terminal.details.get("exception_type")
            if isinstance(exception_type, str):
                facts.append(f"Exception type: {exception_type}.")
            reason = terminal.details.get("reason")
            if isinstance(reason, str):
                facts.append(f"Cancellation reason code: {reason}.")
        facts.append(f"Observed {terminal.offset_ms} ms after the trace started.")
        if turn_completed:
            facts.append("A turn in this trace completed before the failure.")
    if trace.truncated:
        facts.append("The timeline was truncated; earlier or middle events may be missing.")
    stage_key = failing_stage or ("turn" if terminal else None)
    next_evidence = [_NEXT_EVIDENCE[stage_key]] if stage_key in _NEXT_EVIDENCE else []
    if not next_evidence:
        next_evidence = ["Check Rex logs and service status for this time."]
    return {
        "trace_id": trace.trace_id,
        "outcome": trace.outcome,
        "failing_stage": failing_stage,
        # Repeated fixed sentences add no information and only lengthen previews.
        "facts": list(dict.fromkeys(facts)),
        "next_evidence": next_evidence,
        "complete_timeline": not trace.truncated,
    }


# Process installation ---------------------------------------------------------------

_installed: FlightRecorder | None = None
_install_lock = Lock()


def install_flight_recorder(recorder: FlightRecorder | None) -> None:
    """Install (or remove with None) the process recorder used by every TurnEngine."""
    global _installed
    with _install_lock:
        _installed = recorder


def current_flight_recorder() -> FlightRecorder | None:
    return _installed


@contextmanager
def turn_recording(
    context: TurnContext, on_event: EventObserver | None
) -> Iterator[EventObserver | None]:
    """Bind the recorder and verifier observations to one TurnEngine execution."""
    recorder = current_flight_recorder()
    if recorder is None:
        yield on_event
        return
    key = object()

    def observe(event: TurnEvent) -> None:
        try:
            recorder.observe(event, turn_key=key, context=context)
        finally:
            if on_event is not None:
                on_event(event)

    token = _ACTIVE_TURN_TRACE.set((recorder, key))
    try:
        yield observe
    finally:
        _ACTIVE_TURN_TRACE.reset(token)


def record_tool_verification(state: str) -> None:
    """Record only a fixed verifier state for the current turn, if one is active."""
    active = _ACTIVE_TURN_TRACE.get()
    if active is not None:
        recorder, key = active
        recorder._observe_verifier(key, state)


def record_warm_lease(admission: str, *, waited: bool, duration_ms: float | None = None) -> None:
    """Record a warm engine admission for the current turn or voice trace, if any."""
    recorder = current_flight_recorder()
    if recorder is None:
        return
    active = _ACTIVE_TURN_TRACE.get()
    turn_key = active[1] if active is not None and active[0] is recorder else None
    recorder.record_warm_lease(admission, waited=waited, duration_ms=duration_ms, turn_key=turn_key)


def install_from_settings(settings: object) -> FlightRecorder | None:
    """Install a recorder only when the owner enabled ``innovations.flight_recorder``."""
    enabled = getattr(settings, "flight_recorder_enabled", False) is True
    with _install_lock:
        global _installed
        if not enabled:
            if _installed is not None:
                _installed.retire()
            _installed = None
        elif _installed is None:
            _installed = FlightRecorder()
        return _installed


@contextmanager
def voice_interaction_trace() -> Iterator[None]:
    """Voice loop helper: a no-op when no recorder is installed."""
    recorder = current_flight_recorder()
    if recorder is None:
        yield
        return
    with recorder.voice_interaction():
        yield


def record_voice_stage(stage: str, outcome: str, *, duration_ms: float | None = None) -> None:
    recorder = current_flight_recorder()
    if recorder is not None:
        recorder.record_stage(stage, outcome, duration_ms=duration_ms)
