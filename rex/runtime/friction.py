"""Innovation C9: owner-only friction report from content-free turn timelines.

The report reads only one validated owner's finished C4 flight-recorder traces
and counts where turns ended badly or slowly. It distinguishes friction Rex can
improve (its own failures, timeouts, unverified actions and slow completions)
from causes it should not be blamed for: an unavailable service, a permission
denial or the person cancelling. A failure followed quickly by another turn is
reported only as a possible retry, a hypothesis, because the recorder holds no
request content to prove it was the same request.

Nothing here infers emotion, reads audio or text, or changes code, prompts,
permissions or settings. Off unless ``innovations.friction_report`` is exactly
true, and empty unless the flight recorder is also on.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from rex.runtime.events import EventKind
from rex.runtime.flight_recorder import FlightRecorder, RecordedTrace, explain_trace

SCHEMA = "askrex.friction_report.v1"
RETRY_WINDOW_SECONDS = 120.0
SLOW_TURN_MS = 8_000.0
MIN_CONFIDENT_COUNT = 2

IMPROVABLE = "rex_improvable"
UNAVAILABLE = "service_unavailable"
NOT_REX = "not_attributed_to_rex"
HYPOTHESIS = "hypothesis"


@dataclass(frozen=True)
class _Finding:
    cause: str
    attribution: str
    evidence: str  # "observed" or "inferred"
    duration_ms: float


def _details(trace: RecordedTrace, name: str) -> list[dict[str, Any]]:
    return [dict(e.details) for e in trace.events if e.name == name]


def _duration_ms(trace: RecordedTrace) -> float:
    # Stage durations describe work that already elapsed at the recorded offset.
    return max((event.offset_ms for event in trace.events), default=0.0)


def classify(trace: RecordedTrace, *, slow_turn_ms: float = SLOW_TURN_MS) -> _Finding | None:
    """Attribute one finished trace, or ``None`` when it shows no friction."""
    duration = _duration_ms(trace)
    if trace.outcome == "cancelled":
        reasons = {d.get("reason") for d in _details(trace, EventKind.CANCELLED.value)}
        if reasons == {"caller_cancelled"}:
            return _Finding("caller_cancelled", NOT_REX, "observed", duration)
        if reasons == {"task_cancelled"}:
            return _Finding("task_cancelled", NOT_REX, "observed", duration)
        return _Finding("cancellation_reason_unknown", NOT_REX, "observed", duration)
    if trace.outcome in {"failed", "timeout"}:
        kinds = {d.get("exception_type") for d in _details(trace, "failed")}
        if "PermissionError" in kinds:
            return _Finding("permission_denied", NOT_REX, "observed", duration)
        if "ConnectionError" in kinds:
            return _Finding("service_unavailable", UNAVAILABLE, "observed", duration)
        if trace.outcome == "timeout" or "TimeoutError" in kinds:
            return _Finding("timeout", IMPROVABLE, "observed", duration)
        stage = explain_trace(trace).get("failing_stage") or "unknown"
        return _Finding(f"failure_at_{stage}", IMPROVABLE, "observed", duration)
    if any(
        d.get("outcome") in {"unverified", "failed"}
        for d in _details(trace, "independent_verification")
    ):
        return _Finding("action_unverified", IMPROVABLE, "observed", duration)
    if any(d.get("status") == "evidence_unavailable" for d in _details(trace, "response_progress")):
        return _Finding("answer_withheld_for_evidence", UNAVAILABLE, "observed", duration)
    if duration >= slow_turn_ms:
        return _Finding("slow_completion", IMPROVABLE, "observed", duration)
    return None


def build_report(
    timeline: Sequence[tuple[int, RecordedTrace]],
    *,
    retry_window_seconds: float = RETRY_WINDOW_SECONDS,
    slow_turn_ms: float = SLOW_TURN_MS,
) -> dict[str, Any]:
    """Rank friction for one owner's ``(start_ns, trace)`` timeline, oldest first."""
    findings: list[_Finding] = []
    ordered = sorted(timeline, key=lambda item: item[0])
    starts = [started for started, _ in ordered]
    for index, (started, trace) in enumerate(ordered):
        finding = classify(trace, slow_turn_ms=slow_turn_ms)
        if finding is not None:
            findings.append(finding)
        if trace.is_failure and trace.outcome != "cancelled" and trace.events:
            finished = started + round(_duration_ms(trace) * 1_000_000)
            next_index = bisect_left(starts, finished, lo=index + 1)
            if (
                next_index < len(starts)
                and starts[next_index] - finished <= retry_window_seconds * 1e9
            ):
                findings.append(
                    _Finding("possible_retry_after_failure", HYPOTHESIS, "inferred", 0.0)
                )

    groups: dict[str, dict[str, Any]] = {}
    for f in findings:
        group = groups.setdefault(
            f.cause,
            {
                "cause": f.cause,
                "attribution": f.attribution,
                "evidence": f.evidence,
                "count": 0,
                "time_ms": 0.0,
            },
        )
        group["count"] += 1
        group["time_ms"] = round(group["time_ms"] + f.duration_ms, 3)
    for group in groups.values():
        if group["evidence"] == "inferred":
            group["confidence"] = "hypothesis"
        else:
            group["confidence"] = "low" if group["count"] < MIN_CONFIDENT_COUNT else "repeated"

    def rank(group: dict[str, Any]) -> tuple[int, float]:
        return (-group["count"], -group["time_ms"])

    def by_kind(kinds: set[str]) -> list[dict[str, Any]]:
        return sorted((g for g in groups.values() if g["attribution"] in kinds), key=rank)

    return {
        "schema": SCHEMA,
        "turns_reviewed": len(ordered),
        "improvement_candidates": by_kind({IMPROVABLE}),
        "unavailable_services": by_kind({UNAVAILABLE}),
        "not_attributed_to_rex": by_kind({NOT_REX}),
        "hypotheses": by_kind({HYPOTHESIS}),
        "limits": [
            "Counts come from content-free timelines kept for a short time in this process.",
            "Turns without a validated personal owner, such as shared microphone stages, are excluded.",
            "A possible retry is a hypothesis because the recorder holds no request text.",
        ],
    }


def friction_report_for_owner(
    settings: object, recorder: FlightRecorder | None, owner_id: str
) -> dict[str, Any] | None:
    """The owner's report when both the friction and flight recorder features are on."""
    if getattr(settings, "friction_report_enabled", False) is not True or recorder is None:
        return None
    return build_report(recorder.owner_traces(owner_id))


__all__ = ["SCHEMA", "build_report", "classify", "friction_report_for_owner"]
