"""Interactive-session Voice Agent for the persistent Rex background runtime."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any

from rex.assistant_errors import (
    AudioDeviceError,
    TextToSpeechError,
    WakeWordError,
    WakeWordInferenceError,
)
from rex.background.core_client import CoreAssistantProxy, CoreClient
from rex.background.listening import background_listening_allowed
from rex.background.paths import BackgroundPaths
from rex.background.types import ComponentHealth, HealthState
from rex.identity import resolve_active_user, validate_user_id
from rex.runtime.foreground import ForegroundActivity
from rex.voice_loop import build_voice_loop

_VOICE_HEALTH_HEARTBEAT_SECONDS = 1.0
_WAKE_PROGRESS_TIMEOUT_SECONDS = 30.0
_RUNTIME_AUDIO_DETAIL_CODES = frozenset(
    {"microphone_unavailable", "speaker_unavailable", "wakeword_unavailable"}
)


class _CoreUnavailable(RuntimeError):
    """Internal marker for unreadable or invalid local Core endpoint metadata."""


class _WakeDetectionStalled(RuntimeError):
    """The armed wake listener did not complete another frame."""


@dataclass(frozen=True, slots=True)
class VoiceAgentRuntime:
    """Constructed Voice Agent components before the audio loop is run."""

    proxy: CoreAssistantProxy
    loop: Any


def build_voice_agent(
    user_id: str,
    paths: BackgroundPaths,
    *,
    activation_mode: str = "wake-word",
    origin_device_id: str | None = None,
    diagnostic_callback: Callable[[dict[str, object]], None] | None = None,
    wake_event_callback: Callable[[dict[str, object]], None] | None = None,
    track_foreground: bool = False,
) -> VoiceAgentRuntime:
    """Build the canonical voice loop with Core as the Assistant implementation."""

    fallback_user_id = validate_user_id(user_id)
    if activation_mode not in {"hold-to-talk", "wake-word"}:
        raise ValueError(f"Unsupported voice activation mode: {activation_mode!r}")

    try:
        client = CoreClient.from_endpoint_file(paths.core_endpoint_file)
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError) as exc:
        raise _CoreUnavailable from exc

    proxy = CoreAssistantProxy(
        client=client,
        user_id=fallback_user_id,
        user_resolver=resolve_active_user,
        origin_device_id=origin_device_id,
    )
    loop = build_voice_loop(
        proxy,
        activation_mode=activation_mode,
        diagnostic_callback=diagnostic_callback,
        wake_event_callback=wake_event_callback,
        foreground=ForegroundActivity(paths.state_dir) if track_foreground else None,
    )
    return VoiceAgentRuntime(proxy=proxy, loop=loop)


@dataclass(slots=True)
class _VoiceAgentHealth:
    """Keep diagnostics and the wake progress deadline local to one voice loop."""

    paths: BackgroundPaths
    state: HealthState
    terminal_detail_code: str | None = None
    wake_progress_deadline: float | None = None

    def publish(self) -> None:
        if (
            self.state is HealthState.READY
            and self.wake_progress_deadline is not None
            and monotonic() >= self.wake_progress_deadline
            and not self.paths.stop_file.exists()
        ):
            raise _WakeDetectionStalled
        _publish_health(self.paths, self.state, self.terminal_detail_code)

    def runtime_diagnostic(self, diagnostic: dict[str, object]) -> None:
        code = diagnostic.get("code")
        if not isinstance(code, str) or code not in _RUNTIME_AUDIO_DETAIL_CODES:
            return
        self.state, self.terminal_detail_code = HealthState.UNAVAILABLE, code
        self.publish()

    def wake_event(self, event: dict[str, object]) -> None:
        extra = event.get("extra")
        if not isinstance(extra, dict):
            return
        kind = extra.get("event")
        completed_frame = kind == "wakeword_attempt" and extra.get("detector_ready") is True
        if (
            self.state is HealthState.STARTING
            and completed_frame
            and not self.paths.stop_file.exists()
        ):
            self.state = HealthState.READY
            self.wake_progress_deadline = monotonic() + _WAKE_PROGRESS_TIMEOUT_SECONDS
            self.publish()
        elif self.state is HealthState.READY:
            if kind == "wakeword_listening_cycle_ended":
                self.wake_progress_deadline = None
            elif completed_frame or kind == "wakeword_listening_cycle_started":
                self.wake_progress_deadline = monotonic() + _WAKE_PROGRESS_TIMEOUT_SECONDS


async def run_voice_agent(
    user_id: str,
    paths: BackgroundPaths,
    *,
    activation_mode: str = "wake-word",
    origin_device_id: str | None = None,
    track_foreground: bool = False,
) -> ComponentHealth:
    """Run one Voice Agent lifecycle and return content-free terminal health."""

    # Validate caller configuration before mapping runtime failures so a bad
    # configured profile never masquerades as a transient Core/audio outage.
    validate_user_id(user_id)
    if activation_mode not in {"hold-to-talk", "wake-word"}:
        raise ValueError(f"Unsupported voice activation mode: {activation_mode!r}")

    if not background_listening_allowed(paths):
        return _publish_health(paths, HealthState.PAUSED, "listening_paused")

    state = HealthState.STARTING if activation_mode == "wake-word" else HealthState.READY
    health = _VoiceAgentHealth(paths, state)
    try:
        runtime = build_voice_agent(
            user_id,
            paths,
            activation_mode=activation_mode,
            origin_device_id=origin_device_id,
            diagnostic_callback=health.runtime_diagnostic,
            wake_event_callback=health.wake_event if activation_mode == "wake-word" else None,
            track_foreground=track_foreground,
        )
    except _CoreUnavailable:
        return _publish_health(paths, HealthState.DEGRADED, "core_unavailable")
    except AudioDeviceError:
        return _publish_health(paths, HealthState.UNAVAILABLE, "microphone_unavailable")
    except TextToSpeechError:
        return _publish_health(paths, HealthState.UNAVAILABLE, "speaker_unavailable")
    except WakeWordError:
        return _publish_health(paths, HealthState.UNAVAILABLE, "wakeword_unavailable")

    # Audio setup can take long enough for consent to change before capture starts.
    if not background_listening_allowed(paths):
        return _publish_health(paths, HealthState.PAUSED, "listening_paused")

    health.publish()
    try:
        await _run_loop_with_health_heartbeat(runtime.loop, paths, health.publish)
    except _WakeDetectionStalled:
        # Cancelling an asyncio wait does not stop a native detector thread.
        # Publish before asyncio.run() joins the executor so the supervisor can
        # retire this exact process even if the detector never returns.
        return _publish_health(paths, HealthState.FAILED, "wakeword_unavailable")
    except WakeWordInferenceError:
        return _publish_health(paths, HealthState.UNAVAILABLE, "wakeword_unavailable")
    if health.terminal_detail_code is not None:
        return _publish_health(paths, HealthState.UNAVAILABLE, health.terminal_detail_code)
    return _publish_health(paths, HealthState.STOPPED, None)


async def _run_loop_with_health_heartbeat(
    loop: Any, paths: BackgroundPaths, publish_health: Callable[[], None]
) -> None:
    loop_task = asyncio.create_task(loop.run())
    heartbeat_task = asyncio.create_task(_health_heartbeat(publish_health))
    stop_task = asyncio.create_task(_wait_for_stop_request(paths))
    try:
        done, _pending = await asyncio.wait(
            {loop_task, heartbeat_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if stop_task in done:
            loop_task.cancel()
            with suppress(asyncio.CancelledError):
                await loop_task
            return
        if heartbeat_task in done:
            heartbeat_error = heartbeat_task.exception()
            if heartbeat_error is not None:
                loop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await loop_task
                raise heartbeat_error
        await loop_task
    finally:
        tasks = (loop_task, heartbeat_task, stop_task)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _wait_for_stop_request(paths: BackgroundPaths) -> None:
    while not paths.stop_file.exists():
        await asyncio.sleep(0.05)


async def _health_heartbeat(publish_health: Callable[[], None]) -> None:
    while True:
        await asyncio.sleep(_VOICE_HEALTH_HEARTBEAT_SECONDS)
        publish_health()


def _health(state: HealthState, detail_code: str | None) -> ComponentHealth:
    return ComponentHealth(
        component="voice_agent",
        state=state,
        detail_code=detail_code,
        observed_at=time.time(),
        pid=os.getpid(),
    )


def _publish_health(
    paths: BackgroundPaths, state: HealthState, detail_code: str | None
) -> ComponentHealth:
    health = _health(state, detail_code)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=paths.state_dir,
            prefix=".voice-agent-health.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(health.to_dict(), handle, separators=(",", ":"), ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, paths.voice_agent_health_file)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return health
