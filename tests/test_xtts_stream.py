"""No-GPU tests for the bounded XTTS playback worker."""

from __future__ import annotations

import threading
import unittest
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import numpy as np

from rex.assistant_errors import AudioDeviceError
from rex.runtime.cancellation import TurnCancelledError
from rex.voice.xtts_stream import play_xtts_stream


def _piece(value: float, size: int = 240) -> Mock:
    tensor = Mock()
    tensor.detach().float().cpu().numpy.return_value = np.full(size, value, dtype=np.float32)
    return tensor


class TestXttsStream(unittest.TestCase):
    def setUp(self) -> None:
        self.model = Mock()
        self.model.config.audio.output_sample_rate = 24000
        self.model.speaker_manager.speakers = {
            "A": {"speaker_embedding": "embedding", "gpt_cond_latent": "latent"}
        }
        self.engine = SimpleNamespace(synthesizer=SimpleNamespace(tts_model=self.model))
        self.sd = Mock()
        self.stream = self.sd.OutputStream.return_value
        self.stream.write_available = 512
        self.stop = threading.Event()

    def play(self, pieces: Iterator[Any], **kwargs: Any) -> float:
        self.model.inference_stream.return_value = pieces
        return play_xtts_stream(
            self.engine,
            "Hello.",
            language="en",
            speed=1.05,
            speaker=kwargs.get("speaker", "A"),
            speaker_wav=kwargs.get("speaker_wav"),
            device=kwargs.get("device", 0),
            cancelled=self.stop.is_set,
            sounddevice=self.sd,
        )

    def test_plays_before_last_chunk_and_drains_in_order(self) -> None:
        written = threading.Event()
        self.stream.write.side_effect = lambda data: written.set()

        def generate() -> Iterator[Any]:
            yield _piece(0.5)
            self.assertTrue(written.wait(2))
            yield _piece(-0.25, 650)
            yield _piece(0)

        delay = self.play(generate())
        self.assertGreaterEqual(delay, 0.03)
        self.model.inference_stream.assert_called_once_with(
            "Hello.", "en", "latent", "embedding", stream_chunk_size=10, speed=1.05
        )
        self.sd.OutputStream.assert_called_once_with(
            samplerate=24000, device=0, channels=1, dtype="float32"
        )
        pcm = np.concatenate([c.args[0] for c in self.stream.write.call_args_list])
        np.testing.assert_array_equal(pcm, np.repeat([0.5, -0.25, 0.0], [240, 650, 240]))
        self.stream.stop.assert_called_once()
        self.stream.close.assert_called_once()
        self.stream.abort.assert_not_called()

    def test_alternate_conditioning_key_and_small_device_buffer(self) -> None:
        self.model.speaker_manager.speakers["B"] = {
            "gpt_conditioning_latents": "cached",
            "speaker_embedding": "style",
        }
        self.stream.write_available = 64
        self.play((_piece(0.5) for _ in range(1)), speaker="B")
        self.assertEqual(self.model.inference_stream.call_args.args[-2:], ("cached", "style"))
        lengths = [len(c.args[0]) for c in self.stream.write.call_args_list]
        self.assertEqual(lengths, [64, 64, 64, 48])

    def test_explicit_reference_precedes_builtin_voice(self) -> None:
        self.model.get_conditioning_latents.return_value = ("ref", "style")
        self.play((_piece(0.1) for _ in range(1)), speaker_wav=__file__)
        self.model.get_conditioning_latents.assert_called_once_with(audio_path=[__file__])
        self.assertEqual(self.model.inference_stream.call_args.args[-2:], ("ref", "style"))

    def test_no_implicit_device_or_speaker_substitution(self) -> None:
        for options in ({"device": None}, {"device": -1}, {"device": True}, {"speaker": "B"}):
            with self.subTest(options=options), self.assertRaises(AudioDeviceError):
                self.play((_piece(0.1) for _ in range(1)), **options)
        self.sd.OutputStream.assert_not_called()
        self.model.inference_stream.assert_not_called()

    def test_quiet_initial_audio_is_preserved(self) -> None:
        self.play(_piece(level) for level in (0.005, 0.0, 0.6))
        actual = np.concatenate([c.args[0] for c in self.stream.write.call_args_list])
        expected = np.repeat(np.array([0.005, 0.0, 0.6], dtype=np.float32), 240)
        np.testing.assert_array_equal(actual, expected)

    def test_cancel_during_device_query_prevents_write(self) -> None:
        def cancel() -> int:
            self.stop.set()
            return 240

        with patch.object(
            type(self.stream), "write_available", property(lambda _: cancel()), create=True
        ):
            with self.assertRaises(TurnCancelledError):
                self.play(_piece(0.5) for _ in range(1))
        self.stream.write.assert_not_called()
        self.stream.abort.assert_called_once()

    def test_silent_empty_and_invalid_results_fail(self) -> None:
        for samples in ([], [0.0], [float("nan")], [float("inf")]):
            with self.subTest(samples=samples), self.assertRaises(AudioDeviceError):
                self.play(_piece(x) for x in samples)
        self.sd.OutputStream.assert_not_called()

    def test_cancellation_stops_at_next_block_and_releases_device(self) -> None:
        self.stream.write.side_effect = lambda data: self.stop.set()
        with self.assertRaises(TurnCancelledError):
            self.play(_piece(0.5, 1440) for _ in range(1))
        self.stream.write.assert_called_once()
        self.stream.abort.assert_called_once()
        self.stream.close.assert_called_once()

    def test_underflow_does_not_report_success_or_replay(self) -> None:
        self.stream.write.return_value = True
        with self.assertRaisesRegex(AudioDeviceError, "underflow"):
            self.play(_piece(0.5) for _ in range(1))
        self.stream.stop.assert_called_once()
        self.stream.close.assert_called_once()

    def test_unresponsive_device_aborts_instead_of_writing(self) -> None:
        self.stream.write_available = 0
        with patch("rex.voice.xtts_stream._STALL_LIMIT", 0.001):
            with self.assertRaisesRegex(AudioDeviceError, "stalled"):
                self.play(_piece(0.5) for _ in range(1))
        self.stream.write.assert_not_called()
        self.stream.abort.assert_called_once()
        self.stream.close.assert_called_once()

    def test_output_failure_unblocks_producer_and_closes_generator(self) -> None:
        closed = threading.Event()

        def generate() -> Iterator[Any]:
            try:
                while True:
                    yield _piece(0.5)
            finally:
                closed.set()

        self.stream.write.side_effect = OSError("private device information")
        with self.assertRaisesRegex(AudioDeviceError, "^Local XTTS streaming failed[.]$"):
            self.play(generate())
        self.assertTrue(closed.is_set())
        self.stream.abort.assert_called_once()
        self.stream.close.assert_called_once()

    def test_failed_generator_aborts_waiting_consumer(self) -> None:
        written = threading.Event()
        self.stream.write.side_effect = lambda data: written.set()

        def generate() -> Iterator[Any]:
            yield _piece(0.5)
            self.assertTrue(written.wait(2))
            raise ValueError("private transcript")

        with self.assertRaisesRegex(AudioDeviceError, "^Local XTTS streaming failed[.]$"):
            self.play(generate())
        self.stream.abort.assert_called_once()
        self.stream.close.assert_called_once()
