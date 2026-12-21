"""Stream an XTTS reply to a single local speaker inside a foreground worker."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event
from time import perf_counter, sleep
from typing import Any

from rex.assistant_errors import AudioDeviceError
from rex.runtime.cancellation import TurnCancelledError

_PREROLL = 0.030
_POLL = 0.020
_STALL_LIMIT = 2.0


def verbalize_equation(text: str) -> str:
    """Spell operators only in complete English arithmetic replies for XTTS."""
    equation = re.fullmatch(
        r"([0-9]{1,15})\s*([+*/-])\s*([0-9]{1,15})\s*=\s*(-?[0-9]{1,15})\.?", text
    )
    if equation is None:
        return text
    left, op, right, result = equation.groups()
    words = {"+": "plus", "-": "minus", "*": "times", "/": "divided by"}
    return f"{left} {words[op]} {right} equals {result.replace('-', 'negative ')}."


def load_cached_xtts(factory: Callable[..., Any]) -> Any:
    """Use a locally provisioned, already licensed XTTS v2 installation."""
    from trainer.io import get_user_data_dir

    root = Path(get_user_data_dir("tts")) / "tts_models--multilingual--multi-dataset--xtts_v2"
    required = ("model.pth", "config.json", "vocab.json", "speakers_xtts.pth", "tos_agreed.txt")
    if not all((root / name).is_file() for name in required):
        raise AudioDeviceError("The local XTTS v2 cache is incomplete.")
    return factory(
        model_path=str(root / "model.pth"),
        config_path=str(root / "config.json"),
        progress_bar=False,
    )


def _conditioning(model: Any, speaker_wav: str | None, speaker: str | None) -> tuple[Any, Any]:
    if speaker_wav:
        if not Path(speaker_wav).is_file():
            raise AudioDeviceError("The requested XTTS reference is unavailable.")
        latent, embedding = model.get_conditioning_latents(audio_path=[str(speaker_wav)])
        return latent, embedding
    if not speaker or speaker not in model.speaker_manager.speakers:
        raise AudioDeviceError("The selected XTTS speaker is unavailable.")
    voice = model.speaker_manager.speakers[speaker]
    # Bundled speaker tables and newer Coqui voice files use distinct keys.
    latent = voice.get("gpt_cond_latent")
    if latent is None:
        latent = voice["gpt_conditioning_latents"]
    return latent, voice["speaker_embedding"]


def _pcm(pieces: Iterator[Any], check: Callable[[], None]) -> Iterator[Any]:
    import numpy as np

    started = False
    audible = False
    for piece in pieces:
        check()
        pcm = piece.detach().float().cpu().numpy().reshape(-1)
        if not np.isfinite(pcm).all():
            raise AudioDeviceError("XTTS produced invalid samples.")
        if not pcm.size or (not started and not np.any(pcm)):
            continue
        # Preserve quiet consonants and internal pauses. Check audibility separately.
        started = True
        audible = audible or bool(np.any(np.abs(pcm) > 0.01))
        yield np.ascontiguousarray(np.clip(pcm, -1.0, 1.0), dtype=np.float32)
    if not audible:
        raise AudioDeviceError("XTTS produced no audible audio.")


def _play(
    stream: Any,
    pending: Queue[Any],
    check: Callable[[], None],
    started: float,
    ready: float,
    rate: int,
) -> float:
    """Write only available frames. Keep cancellation responsive on a stalled device."""
    first_write = None
    underflow = False
    try:
        sleep(max(0.0, ready - perf_counter()))
        check()
        stream.start()
        while True:
            check()
            try:
                pcm = pending.get(timeout=_POLL)
            except Empty:
                continue
            if pcm is None:
                break
            offset = 0
            deadline = perf_counter() + _STALL_LIMIT
            while offset < len(pcm):
                check()
                room = stream.write_available
                check()
                if room <= 0:
                    if perf_counter() > deadline:
                        raise AudioDeviceError("The selected speaker stalled.")
                    sleep(0.005)
                    continue
                count = min(room, int(rate * _POLL), len(pcm) - offset)
                if first_write is None:
                    first_write = perf_counter() - started
                if stream.write(pcm[offset : offset + count]) is True:
                    underflow = True
                offset += count
                deadline = perf_counter() + _STALL_LIMIT
        check()
        stream.stop()  # Drain the end of the sentence before closing.
        check()
        if underflow:
            raise AudioDeviceError("Audio underflow on selected speaker.")
        if first_write is None:
            raise AudioDeviceError("No audio reached the selected device.")
        return first_write
    except BaseException:
        stream.abort()
        raise
    finally:
        stream.close()


def play_xtts_stream(
    engine: Any,
    text: str,
    *,
    language: str,
    speaker_wav: str | None,
    speaker: str | None,
    speed: float,
    device: int | None,
    cancelled: Callable[[], bool],
    sounddevice: Any,
) -> float:
    """Return seconds to first write. The caller holds the warm and foreground leases."""
    started = perf_counter()
    stopped = Event()

    def check() -> None:
        if stopped.is_set() or cancelled():
            raise TurnCancelledError("xtts_stream_cancelled")

    check()
    if not isinstance(device, int) or isinstance(device, bool) or device < 0:
        raise AudioDeviceError("Select a local output device for streaming.")
    try:
        model = engine.synthesizer.tts_model
        rate = int(model.config.audio.output_sample_rate)
        if rate != 24000:
            raise AudioDeviceError("Unexpected XTTS sample rate.")
        latent, embedding = _conditioning(model, speaker_wav, speaker)
        check()
        pieces = model.inference_stream(
            text, language, latent, embedding, stream_chunk_size=10, speed=speed
        )
        # Bound both memory and stale audio awaiting cancellation. Start the
        # pre-roll only when speech exists, with inference and playback in parallel.
        pending: Queue[Any] = Queue(maxsize=4)
        with closing(pieces):
            frames = _pcm(pieces, check)
            first = next(frames)
            ready = perf_counter() + _PREROLL
            pending.put_nowait(first)

            def play() -> float:
                check()
                stream = sounddevice.OutputStream(
                    samplerate=rate, device=device, channels=1, dtype="float32"
                )
                return _play(stream, pending, check, started, ready, rate)

            # The nested worker is joined before either lease can be released.
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="rex-xtts") as pool:
                playback = pool.submit(copy_context().run, play)

                def enqueue(item: Any) -> None:
                    while True:
                        check()
                        if playback.done():
                            playback.result()  # Surface device errors even with a full queue.
                            raise AudioDeviceError("XTTS playback ended prematurely.")
                        try:
                            pending.put(item, timeout=_POLL)
                            return
                        except Full:
                            continue

                try:
                    for frame in frames:
                        enqueue(frame)
                    enqueue(None)
                    return playback.result()
                finally:
                    stopped.set()
    except (TurnCancelledError, AudioDeviceError):
        raise
    except Exception:
        # Device failures can occur after speech started. Never replay a
        # partial response through another provider or expose native errors.
        raise AudioDeviceError("Local XTTS streaming failed.") from None
