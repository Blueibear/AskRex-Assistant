"""F1/F2/F4: every delivered claim needs support, on streaming and non-streaming paths.

These tests drive the real ``Assistant`` pipeline (routing, dispatch, result
handling, ResponseBuilder, streaming) with a synthetic model, a synthetic
plugin, and a controlled time tool.  All data is synthetic.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

import rex.assistant as assistant_module
from rex.evidence import UNSUPPORTED_FACTUAL_RESPONSE
from rex.openclaw.tool_executor import TextToolObservation
from rex.response.canonical_time import render_time_answer, render_time_result
from rex.tools.result_handler import TOOL_SYNTAX_SUPPRESSED_REPLACEMENT

NEW_YORK = {"location": "New York, NY"}
NINE_AM = {"local_time": "2026-04-22 09:00", "date": "2026-04-22", "timezone": "America/New_York"}
CANONICAL_NINE_AM = "It is 9:00 AM on Wednesday, April 22, 2026 in New York, NY (America/New_York)."


class _Model:
    replies: list[str] = []

    def __init__(self, *args, **kwargs) -> None:
        self.calls = 0

    def _next(self) -> str:
        replies = type(self).replies
        reply = replies[min(self.calls, len(replies) - 1)]
        self.calls += 1
        return reply

    def generate(self, *args, **kwargs) -> str:
        return self._next()

    def stream(self, *args, **kwargs):
        return iter([self._next()])


class _Plugin:
    name = "synthetic-plugin"

    def __init__(self, text: str) -> None:
        self.text = text

    def initialize(self) -> None:
        pass

    def process(self, transcript: str) -> str:
        return self.text

    def shutdown(self) -> None:
        pass


def _clock(result: dict[str, str]):
    def execute(*args, **kwargs):
        return dict(result)

    return execute


def _assistant(tmp_path, *, plugin_text: str | None = None):
    plugins = []
    if plugin_text is not None:
        plugins = [assistant_module.PluginSpec(name=_Plugin.name, plugin=_Plugin(plugin_text))]
    return assistant_module.Assistant(transcripts_dir=tmp_path, user_id="default", plugins=plugins)


def _deliver(tmp_path, replies, transcript, *, plugin_text=None, stream=False, clock=None):
    _Model.replies = list(replies)
    with patch.object(assistant_module, "LanguageModel", _Model):
        if clock is not None:
            ctx = patch("rex.openclaw.tool_executor.execute_tool", _clock(clock))
        else:
            ctx = patch("builtins.id", id)  # no-op context
        with ctx:
            assistant = _assistant(tmp_path, plugin_text=plugin_text)
            if not stream:
                return asyncio.run(assistant.generate_reply(transcript))

            async def collect() -> str:
                chunks = [chunk async for chunk in assistant.stream_reply(transcript)]
                return " ".join(chunk.strip() for chunk in chunks)

            return asyncio.run(collect())


TIME_REQUEST = 'TOOL_REQUEST: {"tool":"time_now","args":{"location":"New York, NY"}}'


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "model_after_tool",
    [
        "The moon has 9 moons.",
        "It is 4:22 AM in New York.",
        "It is 9:00 AM in Boston.",
        "It is not 9:00 AM in New York.",
        "It is 9:00 AM in New York, and the stock is $95.",
        "It's 9:00 AM in New York.",
    ],
)
def test_time_tool_answer_is_rendered_by_rex_not_the_model(tmp_path, stream, model_after_tool):
    delivered = _deliver(
        tmp_path,
        [TIME_REQUEST, model_after_tool],
        "Please check the clock for New York.",
        stream=stream,
        clock=NINE_AM,
    )
    assert delivered == CANONICAL_NINE_AM
    assert "moon" not in delivered and "4:22" not in delivered and "$95" not in delivered


@pytest.mark.parametrize("stream", [False, True])
def test_time_tool_answer_does_not_carry_unverified_plugin_text(tmp_path, stream):
    delivered = _deliver(
        tmp_path,
        [TIME_REQUEST, "It's 9:00 AM."],
        "Please check the clock for New York.",
        plugin_text="The stock is $95.",
        stream=stream,
        clock=NINE_AM,
    )
    assert delivered == CANONICAL_NINE_AM


@pytest.mark.parametrize("stream", [False, True])
def test_inconsistent_time_result_falls_back_to_the_evidence_gate(tmp_path, stream):
    broken = {**NINE_AM, "date": "2026-04-23"}
    delivered = _deliver(
        tmp_path,
        [TIME_REQUEST, "It is 9:00 AM in New York."],
        "Please check the clock for New York.",
        stream=stream,
        clock=broken,
    )
    assert delivered == UNSUPPORTED_FACTUAL_RESPONSE


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "plugin_text",
    [
        "The stock is $95.",
        "Your dentist appointment moved to Friday.",
        "I turned on the kitchen lights.",
        "Cats have three hearts.",
    ],
)
def test_harmless_model_prefix_cannot_admit_unsupported_plugin_text(tmp_path, stream, plugin_text):
    delivered = _deliver(tmp_path, ["Hello!"], "hi", plugin_text=plugin_text, stream=stream)
    assert delivered == UNSUPPORTED_FACTUAL_RESPONSE


@pytest.mark.parametrize("stream", [False, True])
def test_harmless_plugin_text_is_still_delivered(tmp_path, stream):
    delivered = _deliver(
        tmp_path, ["Hello!"], "hi", plugin_text="Let me know if you need anything.", stream=stream
    )
    assert "Hello!" in delivered and "Let me know if you need anything." in delivered


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "reply",
    [
        "Did you know that cats have three hearts?",
        "Did you know cats have three hearts?",
        "Have you heard the moon has nine moons?",
        "Hi there! Did you know bananas are berries?",
        "Which timer do you mean? Spiders have six legs.",
    ],
)
def test_premise_bearing_questions_are_not_conversation(tmp_path, stream, reply):
    assert _deliver(tmp_path, [reply], "hi", stream=stream) == UNSUPPORTED_FACTUAL_RESPONSE


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "reply",
    [
        "Hello! How can I help?",
        "Which timer do you mean?",
        "Sorry, I didn't catch that. Could you repeat it?",
        "Would you like me to check today's weather?",
        "I'm not sure what you mean.",
    ],
)
def test_normal_conversation_stays_usable(tmp_path, stream, reply):
    assert _deliver(tmp_path, [reply], "hi", stream=stream) == reply


@pytest.mark.parametrize("stream", [False, True])
def test_model_copying_a_control_message_is_still_validated(tmp_path, stream):
    # A matching string is not first-party execution state (F2).
    reply = f"{TOOL_SYNTAX_SUPPRESSED_REPLACEMENT} The stock is $95."
    assert _deliver(tmp_path, [reply], "hi", stream=stream) == UNSUPPORTED_FACTUAL_RESPONSE


def test_render_time_result_validates_every_field() -> None:
    assert render_time_result(NEW_YORK, NINE_AM) == CANONICAL_NINE_AM
    assert render_time_result({}, NINE_AM) == (
        "It is 9:00 AM on Wednesday, April 22, 2026 (America/New_York)."
    )
    assert render_time_result(NEW_YORK, {**NINE_AM, "timezone": "Mars/Olympus"}) is None
    assert render_time_result(NEW_YORK, {**NINE_AM, "local_time": "nine"}) is None
    assert render_time_result(NEW_YORK, {**NINE_AM, "date": "2026-04-23"}) is None
    assert render_time_result(NEW_YORK, {"error": "unavailable"}) is None
    assert render_time_result({"location": "<script>"}, NINE_AM) == (
        "It is 9:00 AM on Wednesday, April 22, 2026 (America/New_York)."
    )


def test_render_time_answer_refuses_when_any_observation_is_invalid() -> None:
    good = TextToolObservation("time_now", NEW_YORK, NINE_AM, "line")
    bad = TextToolObservation("time_now", NEW_YORK, {**NINE_AM, "date": "x"}, "line")
    other = TextToolObservation("web_search", {}, {"items": []}, "line")
    assert render_time_answer([good, other]) == CANONICAL_NINE_AM
    assert render_time_answer([good, bad]) is None
    assert render_time_answer([other]) is None
