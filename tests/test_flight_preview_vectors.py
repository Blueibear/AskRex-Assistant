"""Shared C4 preview vectors: real Core output that the desktop validator must accept.

The vectors in ``tests/fixtures/flight_preview_vectors.json`` are produced by the real
recorder, TurnEngine, verifier hook and warm-engine hook with a fixed clock and trace
IDs. ``gui/tests/turnDiagnostics.test.ts`` feeds the same file through the Electron
projection. Regenerate after an intended recorder change with
``REX_WRITE_FLIGHT_VECTORS=1``, then review the diff.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from rex.background.desktop_agent import MAX_DESKTOP_FLIGHT_PREVIEW_CHARS
from rex.runtime import AuthorizationSnapshotRef, EventKind, TurnContext, TurnEngine
from rex.runtime.flight_recorder import (
    EXPORT_SCHEMA,
    FlightRecorder,
    current_flight_recorder,
    install_flight_recorder,
    record_tool_verification,
    record_warm_lease,
)

VECTORS = Path(__file__).parent / "fixtures" / "flight_preview_vectors.json"
OWNER = "vector-owner"


def _context() -> TurnContext:
    return TurnContext.create(
        user_id=OWNER,
        scope="user",
        source="electron",
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("policy", "permissions"),
        identity_resolution="explicit",
    )


def _recorder() -> FlightRecorder:
    now = [0]
    ids = iter(f"{index:012x}" for index in range(1, 100))

    def clock() -> int:
        now[0] += 1_250_000
        return now[0]

    return FlightRecorder(clock=clock, make_trace_id=lambda: next(ids))


def _preview(recorder: FlightRecorder) -> dict[str, object]:
    preview = recorder.preview_for_owner(OWNER, latest_only=True, explain=True)
    return {"schema": preview["schema"], "enabled": True, "traces": preview["traces"]}


def _tool_heavy(_events) -> str:
    for _ in range(32):  # 64 verifier events plus the turn events exceed the 64-event bound.
        record_tool_verification("started")
        record_tool_verification("verified")
    return "private reply"


def _failed_engine(events) -> None:
    events.emit(EventKind.MODEL_PROGRESS, {"status": "started"})
    record_warm_lease("resident", waited=True, duration_ms=42.5)
    record_warm_lease("failed", waited=False, duration_ms=3.0)
    raise MemoryError("private detail")


def _mixed(events) -> str:
    events.emit(EventKind.ROUTE_PROGRESS, {"stage": "model_router"})
    record_warm_lease("loaded", waited=False, duration_ms=812.125)
    events.emit(EventKind.MODEL_PROGRESS, {"status": "returned"})
    record_tool_verification("started")
    record_tool_verification("unverified")
    events.emit(
        EventKind.RESPONSE_PROGRESS,
        {"stage": "response_builder", "status": "evidence_unavailable"},
    )
    return "private reply"


def build_vectors() -> dict[str, object]:
    vectors = []
    previous = current_flight_recorder()
    try:
        for name, turn in (
            ("tool_heavy_truncated", _tool_heavy),
            ("failed_engine_load", _failed_engine),
            ("mixed_completed", _mixed),
        ):
            recorder = _recorder()
            install_flight_recorder(recorder)
            try:
                TurnEngine().execute(_context(), turn)
            except MemoryError:
                pass
            vectors.append({"name": name, "preview": _preview(recorder)})
    finally:
        install_flight_recorder(previous)
    return {
        "schema": EXPORT_SCHEMA,
        "max_reply_chars": MAX_DESKTOP_FLIGHT_PREVIEW_CHARS,
        "vectors": vectors,
    }


@pytest.mark.unit
def test_shared_preview_vectors_match_real_core_output():
    built = build_vectors()
    if os.environ.get("REX_WRITE_FLIGHT_VECTORS") == "1":
        VECTORS.write_text(json.dumps(built, indent=2) + "\n", encoding="utf-8", newline="\n")
    assert json.loads(VECTORS.read_text(encoding="utf-8")) == built


@pytest.mark.unit
def test_vectors_fit_the_core_reply_cap_and_hold_no_private_values():
    for vector in build_vectors()["vectors"]:
        preview = vector["preview"]
        reply = json.dumps(preview, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        assert len(reply) <= MAX_DESKTOP_FLIGHT_PREVIEW_CHARS, vector["name"]
        assert len(preview["traces"]) == 1
        for marker in (OWNER, "private reply", "private detail"):
            assert marker not in reply
    heavy = build_vectors()["vectors"][0]["preview"]["traces"][0]
    assert heavy["truncated"] is True and len(heavy["events"]) == 64
    # Repeated verifier sentences are merged, so many tools cannot crowd out other facts.
    assert len(heavy["explanation"]["facts"]) == len(set(heavy["explanation"]["facts"]))
