"""MQTT audio routing pipeline for remote Rex voice nodes."""

from __future__ import annotations

import asyncio
import audioop
import base64
import contextlib
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np

from rex.assistant import Assistant
from rex.assistant_errors import SpeechToTextError, TextToSpeechError
from rex.config import settings
from rex.mqtt_client import RexMQTTClient
from rex.runtime.foreground import configured_foreground_activity, track_runtime_foreground
from rex.runtime.invocation import turn_invocation
from rex.runtime.turn import TurnSource
from rex.voice_loop import (
    SpeechToText,
    TextToSpeech,
    _resolve_voice_reference,
)

logger = logging.getLogger(__name__)
_CAPTURE_IDLE_SECONDS = 30


def _utc_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def _decode_mulaw(payload: str) -> bytes:
    return base64.b64decode(payload)


def _encode_mulaw(pcm_bytes: bytes) -> str:
    return base64.b64encode(pcm_bytes).decode("ascii")


@dataclass
class AudioSession:
    node_id: str
    sample_rate: int = 16000
    codec: str = "mulaw"
    created_at: float = field(default_factory=time.perf_counter)
    sequence: int = 0
    buffer: bytearray = field(default_factory=bytearray)
    metadata: dict[str, Any] = field(default_factory=dict)
    capture_lease: contextlib.ExitStack = field(
        default_factory=contextlib.ExitStack, init=False, repr=False
    )
    capture_timeout: asyncio.TimerHandle | None = field(default=None, init=False, repr=False)

    def finish_capture(self) -> None:
        if self.capture_timeout is not None:
            self.capture_timeout.cancel()
            self.capture_timeout = None
        self.capture_lease.close()

    def append_chunk(self, chunk: bytes, sequence: int | None) -> None:
        if sequence is not None and sequence <= self.sequence:
            logger.warning(
                "Out-of-order chunk for node %s: got %s after %s",
                self.node_id,
                sequence,
                self.sequence,
            )
        if sequence is not None:
            self.sequence = sequence
        self.buffer.extend(chunk)

    def reset(self) -> None:
        self.finish_capture()
        self.buffer.clear()
        self.sequence = 0
        self.metadata.clear()
        self.created_at = time.perf_counter()


class MqttAudioRouter:
    """Handle audio messages from MQTT nodes and route responses."""

    def __init__(
        self,
        *,
        assistant: Assistant,
        mqtt_client: RexMQTTClient | None = None,
        speech_to_text: SpeechToText | None = None,
        text_to_speech: TextToSpeech | None = None,
    ) -> None:
        self._assistant = assistant
        self._client = mqtt_client or RexMQTTClient()
        self._speech_to_text = speech_to_text
        self._text_to_speech = text_to_speech
        self._voice_reference: str | None = None
        self._sessions: dict[str, AudioSession] = {}
        self._pending_tasks: dict[asyncio.Task[Any], AudioSession] = {}
        self._started = False
        self._stopping = False

    async def start(self) -> None:
        if self._started:
            return

        with track_runtime_foreground():
            await self._ensure_components()
        await self._client.add_subscription("rex/audio_in", self._handle_audio_message)
        await self._client.start(wait_connected=True)
        self._started = True
        logger.info("[MQTT] Audio router started.")

    async def stop(self) -> None:
        if not self._started or self._stopping:
            return

        self._stopping = True
        pending = self._pending_tasks.copy()
        for task, session in pending.items():
            task.cancel()
            session.finish_capture()
        try:
            await self._client.stop()
        finally:
            try:
                for session in self._sessions.values():
                    session.finish_capture()
                self._sessions.clear()
                for task in pending:
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            finally:
                self._started = False
                self._stopping = False
        logger.info("[MQTT] Audio router stopped.")

    async def _ensure_components(self) -> None:
        if self._speech_to_text is None:
            try:
                self._speech_to_text = SpeechToText(
                    settings.whisper_model,
                    settings.whisper_device,
                )
            except SpeechToTextError as exc:
                logger.error("[MQTT] Speech-to-text initialisation failed: %s", exc)
                raise

        if self._voice_reference is None:
            self._voice_reference = _resolve_voice_reference()

        if self._text_to_speech is None:
            self._text_to_speech = TextToSpeech(
                language=settings.speak_language,
                default_speaker=self._voice_reference,
            )

    async def _handle_audio_message(self, topic: str, payload: dict[str, Any]) -> None:
        if self._stopping:
            return
        node_id = payload.get("node_id")
        if not node_id:
            logger.warning("[MQTT] audio message missing node_id.")
            return

        sequence = payload.get("sequence")
        audio_b64 = payload.get("audio")
        if not audio_b64:
            logger.warning("[MQTT] audio payload missing 'audio' field for node %s.", node_id)
            return

        try:
            chunk = _decode_mulaw(audio_b64)
        except (ValueError, TypeError) as exc:
            logger.warning("[MQTT] Failed to decode audio chunk from node %s: %s", node_id, exc)
            return

        session = self._sessions.setdefault(node_id, AudioSession(node_id=node_id))
        final = payload.get("end", False) or payload.get("is_final", False)
        activity = configured_foreground_activity()
        if activity is not None:
            # Observe accepted local packets, from the first chunk through the
            # handoff to processing. A silent sender cannot hold a lease forever.
            if session.capture_timeout is None:
                try:
                    session.capture_lease.enter_context(activity.enter())
                except OSError:
                    logger.warning("MQTT audio admission unavailable")
                    self._sessions.pop(node_id, None)
                    return
            else:
                session.capture_timeout.cancel()
            session.capture_timeout = None
            if not final:
                session.capture_timeout = asyncio.get_running_loop().call_later(
                    _CAPTURE_IDLE_SECONDS, session.finish_capture
                )

        sample_rate = payload.get("sample_rate")
        if isinstance(sample_rate, int) and sample_rate > 0:
            session.sample_rate = sample_rate

        codec = payload.get("codec") or payload.get("format")
        if codec:
            session.codec = codec

        session.append_chunk(chunk, sequence if isinstance(sequence, int) else None)

        if final:
            task = asyncio.create_task(
                self._run_session(node_id, session),
                name=f"rex-mqtt-audio-{node_id}",
            )

            self._pending_tasks[task] = session
            task.add_done_callback(self._finish_pending)
            self._sessions.pop(node_id, None)

    def _finish_pending(self, task: asyncio.Task[Any]) -> None:
        self._pending_tasks.pop(task).finish_capture()

    async def _run_session(self, node_id: str, session: AudioSession) -> None:
        with contextlib.ExitStack() as stack:
            activity = configured_foreground_activity()
            if activity is not None:
                try:
                    stack.enter_context(activity.track_workers())
                except OSError as exc:
                    logger.warning("MQTT audio admission unavailable: %s", type(exc).__name__)
                    return
            session.finish_capture()
            await self._process_session(node_id, session)

    async def _process_session(self, node_id: str, session: AudioSession) -> None:
        start = session.created_at

        def duration_ms():
            return round((time.perf_counter() - start) * 1000, 2)

        if self._speech_to_text is None or self._text_to_speech is None:
            logger.error("[MQTT] Cannot process session; STT or TTS unavailable.")
            return

        if session.codec.lower() != "mulaw":
            logger.warning("[MQTT] Unsupported codec '%s' from node %s", session.codec, node_id)
            return

        logger.info("[MQTT] Processing audio session for node %s", node_id)

        try:
            pcm16 = audioop.ulaw2lin(bytes(session.buffer), 2)
            audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        except Exception as exc:
            logger.exception("[MQTT] Failed to decode mu-law audio from node %s: %s", node_id, exc)
            return

        transcript: str | None = None
        try:
            transcript = await self._speech_to_text.transcribe(audio, session.sample_rate)
        except Exception as exc:
            logger.exception("[MQTT] Speech-to-text failed for node %s: %s", node_id, exc)
            await self._publish_error(node_id, "stt_error", str(exc), duration_ms())
            return

        try:
            with turn_invocation(TurnSource.MQTT, device_id=node_id):
                reply = await self._assistant.generate_reply(transcript)
        except Exception as exc:
            logger.exception("[MQTT] LLM generation failed for node %s: %s", node_id, exc)
            await self._publish_error(node_id, "llm_error", str(exc), duration_ms())
            return

        try:
            tts_audio = await self._text_to_speech.synthesise(  # type: ignore[attr-defined]
                reply,
                speaker_wav=self._voice_reference,
            )
        except TextToSpeechError as exc:
            logger.exception("[MQTT] Text-to-speech failed for node %s: %s", node_id, exc)
            await self._publish_error(node_id, "tts_error", str(exc), duration_ms())
            return

        compressed = audioop.lin2ulaw(tts_audio.to_int16().tobytes(), 2)
        payload = {
            "node_id": node_id,
            "timestamp": _utc_iso(),
            "format": "mulaw",
            "sample_rate": tts_audio.sample_rate,
            "audio": _encode_mulaw(compressed),
            "transcript": transcript,
            "reply_text": reply,
            "latency_ms": duration_ms(),
        }

        await self._client.publish(f"rex/tts/{node_id}", payload, qos=1)
        await self._client.publish(
            "rex/audio_out",
            {
                "node_id": node_id,
                "timestamp": payload["timestamp"],
                "type": "reply",
                "transcript": transcript,
                "reply_text": reply,
                "latency_ms": payload["latency_ms"],
            },
            qos=1,
        )

    async def _publish_error(
        self,
        node_id: str,
        error_type: str,
        message: str,
        latency_ms: float,
    ) -> None:
        payload = {
            "node_id": node_id,
            "timestamp": _utc_iso(),
            "type": "error",
            "error": error_type,
            "message": message,
            "latency_ms": latency_ms,
        }
        await self._client.publish("rex/audio_out", payload, qos=1)
