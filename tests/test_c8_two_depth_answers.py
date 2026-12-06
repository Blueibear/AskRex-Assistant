"""Innovation C8: spoken summaries with an owner-scoped "tell me more"."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from rex.response.two_depth import (
    CONTINUATION_OFFER,
    ContinuationStore,
    is_tell_me_more,
    render_two_depth,
)
from tests.test_assistant_latency import _assistant, _Settings

LONG = (
    "The library opens at nine in the morning on weekdays. "
    "Weekend hours run from ten until four in the afternoon. "
    "The children's reading room is on the second floor beside the elevators. "
    "Free parking is available behind the building on Elm Street. "
    "Study rooms can be booked at the front desk for two hours at a time."
)


def test_short_answers_are_spoken_whole() -> None:
    assert render_two_depth("It is sunny.") == render_two_depth("It is sunny.", max_spoken_chars=50)
    assert render_two_depth("It is sunny.").remainder is None


def test_long_answer_speaks_a_verbatim_prefix_and_holds_the_rest() -> None:
    rendering = render_two_depth(LONG)
    assert rendering.remainder is not None
    summary = rendering.spoken.removesuffix(" " + CONTINUATION_OFFER)
    assert rendering.spoken.endswith(CONTINUATION_OFFER)
    assert LONG.startswith(summary)
    assert f"{summary} {rendering.remainder}" == LONG
    assert len(summary) <= 220


@pytest.mark.parametrize(
    "tail",
    [
        "However, it is closed on public holidays.",
        "The elevator is not working this week.",
        "Hours may change during renovations.",
        "The online booking system failed earlier today.",
    ],
)
def test_omitted_qualifications_keep_the_whole_answer(tail: str) -> None:
    text = f"{LONG} {tail}"
    assert render_two_depth(text).spoken == text
    assert render_two_depth(text).remainder is None


def test_unsplittable_or_abbreviated_text_is_not_cut() -> None:
    one = "word " * 80
    assert render_two_depth(one.strip()).remainder is None
    abbreviated = "Dr. Smith " + "sees patients on the third floor every weekday morning " * 5 + "."
    assert render_two_depth(abbreviated).remainder is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("tell me more", True),
        ("Rex, tell me more please.", True),
        ("okay go on", True),
        ("more details", True),
        ("tell me more about quantum physics", False),
        ("don't tell me more", False),
        ("turn on the lights", False),
        ("", False),
    ],
)
def test_tell_me_more_detection(text: str, expected: bool) -> None:
    assert is_tell_me_more(text) is expected


def test_continuations_are_single_use_scoped_and_expiring() -> None:
    now = [0.0]
    store = ContinuationStore(ttl_seconds=10, max_entries=2, clock=lambda: now[0])
    james_voice = store.key("james", "voice", None)
    store.put(james_voice, "rest")
    assert store.take(store.key("cole", "voice", None)) is None
    assert store.take(store.key("james", "voice", "phone-1")) is None
    assert store.take(store.key("james", "mobile", None)) is None
    assert store.take(james_voice) == "rest"
    assert store.take(james_voice) is None

    store.put(james_voice, "rest")
    now[0] = 10.0
    assert store.take(james_voice) is None

    store.put(james_voice, "a")
    store.discard_owner("james")
    assert store.take(james_voice) is None

    for owner in ("a1", "b2", "c3"):
        store.put(store.key(owner, "voice", None), owner)
    assert store.take(store.key("a1", "voice", None)) is None  # oldest evicted
    assert store.take(store.key("c3", "voice", None)) == "c3"
    with pytest.raises(ValueError):
        store.key("../james", "voice", None)


@dataclass
class _TwoDepthSettings(_Settings):
    two_depth_answers_enabled: bool = True


def _harness(monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True):
    from rex.response import two_depth

    monkeypatch.setattr(two_depth, "_STORE", ContinuationStore())
    assistant = _assistant(monkeypatch)
    assistant._settings = _TwoDepthSettings(two_depth_answers_enabled=enabled)
    calls: list[str] = []
    recorded: list[tuple[str, str]] = []

    class _Dispatcher:
        async def dispatch(self, intent, context, transcript, **kwargs):
            calls.append(transcript)
            return SimpleNamespace(response=LONG, model_generated=False)

    monkeypatch.setattr(assistant, "_get_or_create_action_dispatcher", lambda: _Dispatcher())
    original = assistant._record_completion

    def _record(transcript: str, completion: str, *, user_id: str) -> None:
        recorded.append((transcript, completion))
        original(transcript, completion, user_id=user_id)

    monkeypatch.setattr(assistant, "_record_completion", _record)
    return assistant, calls, recorded


def _reply(assistant, text: str, **kwargs) -> str:
    return asyncio.run(assistant.generate_reply(text, **kwargs))


def test_voice_turn_speaks_summary_and_continues_without_new_model_work(monkeypatch) -> None:
    assistant, calls, recorded = _harness(monkeypatch)
    spoken = _reply(assistant, "When is the library open", voice_mode=True)
    assert spoken.endswith(CONTINUATION_OFFER) and spoken != LONG
    assert recorded[-1] == ("When is the library open", LONG)  # history keeps the full answer

    rest = _reply(assistant, "tell me more", voice_mode=True)
    assert f"{spoken.removesuffix(' ' + CONTINUATION_OFFER)} {rest}" == LONG
    assert calls == ["When is the library open"]  # no second dispatch or model call
    assert recorded[-1] == ("tell me more", rest)

    _reply(assistant, "tell me more", voice_mode=True)  # single use: normal pipeline now
    assert calls == ["When is the library open", "tell me more"]


def test_flag_off_and_screen_replies_are_unchanged(monkeypatch) -> None:
    assistant, _, _ = _harness(monkeypatch, enabled=False)
    assert _reply(assistant, "When is the library open", voice_mode=True) == LONG
    assistant, _, _ = _harness(monkeypatch)
    assert _reply(assistant, "When is the library open") == LONG


def test_other_owner_and_unrelated_turns_cannot_receive_the_remainder(monkeypatch) -> None:
    assistant, calls, _ = _harness(monkeypatch)
    _reply(assistant, "When is the library open", voice_mode=True)
    _reply(assistant, "tell me more", voice_mode=True, active_user_id="cole")
    assert calls[-1] == "tell me more"  # cole got the ordinary pipeline, not james's text

    calls.clear()
    _reply(assistant, "When is the library open", voice_mode=True)
    _reply(assistant, "what time is it in Paris", voice_mode=True)
    _reply(assistant, "tell me more", voice_mode=True)
    assert "tell me more" in calls  # the unrelated turn retired the held remainder


def test_omitted_question_keeps_the_whole_answer() -> None:
    asked = f"{LONG} Would you like me to book a study room for you?"
    assert render_two_depth(asked) == render_two_depth(asked, max_spoken_chars=10_000)
    assert render_two_depth(asked).remainder is None
    # A question inside the spoken summary is still heard, so the split remains safe.
    leading = f"Do you mean the main library? {LONG}"
    rendering = render_two_depth(leading)
    assert rendering.remainder is not None
    assert rendering.spoken.startswith("Do you mean the main library?")


@pytest.mark.parametrize("path", ["cache", "intent"])
def test_cached_and_shortcut_voice_replies_use_the_same_summary(monkeypatch, path) -> None:
    assistant, calls, recorded = _harness(monkeypatch)

    class _Router:
        def route(self, transcript, **_kwargs):
            if path == "intent" and transcript == "What can you do":
                return SimpleNamespace(handled=True, intent_type="capability_query", response=LONG)
            return SimpleNamespace(handled=False, intent_type="general", response=None)

    class _Builder:
        def check_cache(self, transcript, *, user_id):
            return LONG if path == "cache" and transcript == "What can you do" else None

    monkeypatch.setattr(assistant, "_get_or_create_intent_router", lambda: _Router())
    monkeypatch.setattr(assistant, "_get_or_create_response_builder", lambda: _Builder())

    spoken = _reply(assistant, "What can you do", voice_mode=True)
    assert spoken.endswith(CONTINUATION_OFFER) and spoken != LONG
    assert recorded[-1] == ("What can you do", LONG)
    rest = _reply(assistant, "tell me more", voice_mode=True)
    assert f"{spoken.removesuffix(' ' + CONTINUATION_OFFER)} {rest}" == LONG
    assert calls == []  # neither reply needed the action dispatcher or a model

    assert _reply(assistant, "What can you do") == LONG  # screen replies stay whole


def test_config_flag_is_strictly_opt_in() -> None:
    from rex.config import AppConfig, load_config

    assert AppConfig().two_depth_answers_enabled is False
    base = {"models": {"llm_provider": "transformers", "llm_model": "sshleifer/tiny-gpt2"}}
    for value, expected in ((True, True), ("true", False), (1, False), (None, False)):
        cfg = load_config(
            json_config={**base, "innovations": {"two_depth_answers": value}}, reload=True
        )
        assert cfg.two_depth_answers_enabled is expected
