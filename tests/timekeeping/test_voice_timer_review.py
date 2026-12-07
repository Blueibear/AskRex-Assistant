from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import rex.voice.loop as voice_loop
import rex.voice_loop as voice_facade
from rex.assistant_errors import TextToSpeechError
from rex.background.core_client import CoreAssistantProxy, CoreProtocolError
from rex.runtime.invocation import current_turn_invocation
from rex.runtime.turn import IdentityResolution, TurnSource
from rex.timekeeping.parser import (
    TimerActionDraft,
    TimerDuration,
    parse_timer_action_draft,
    parse_timer_correction,
    parse_timer_draft,
    parse_timer_name_correction,
    parse_timer_review,
)
from tests.test_voice_loop import DummyListener, _constant_frame


@pytest.mark.parametrize(
    ("transcript", "seconds"),
    [
        ("set a fifty-minute timer", 3000),
        ("start a timer for 50 min.", 3000),
        ("set a timer for 60 min and 5 seconds", None),
        ("set a timer for 5 minutes on the kitchen speaker", None),
        ("set a pasta timer for 5 minutes", None),
        ("set a timer for 0 seconds", None),
    ],
)
def test_review_parses_one_unnamed_timer_duration(transcript, seconds):
    duration = parse_timer_review(transcript)
    assert (duration.seconds if duration else None) == seconds


@pytest.mark.parametrize(
    ("answer", "seconds"),
    [
        ("No, fifteen, not fifty", 900),
        ("No, three seconds", 3),
        ("No, one hour, not 3000 seconds", 3600),
        ("No, fifteen, not 3000 seconds", 15),
        ("No, fifteen", None),
        ("No, fifteen, not forty", None),
        ("No, fifteen minutes or fifty seconds", None),
        ("No, change that one", None),
        ("No, 0 seconds", None),
    ],
)
def test_correction_changes_only_the_current_duration(answer, seconds):
    current = parse_timer_review("set a timer for fifty minutes")
    assert current is not None
    corrected = parse_timer_correction(answer, current)
    assert (corrected.seconds if corrected else None) == seconds


@pytest.mark.parametrize(
    ("answers", "speakers", "event", "expected"),
    [
        (["confirm"], ["alice"], None, 3000),
        (["No, fifteen, not fifty", "confirm"], ["alice"] * 2, None, 900),
        (["No, fifteen, not fifty", "No, 20 seconds", "confirm"], ["alice"] * 3, None, 20),
        (["No, fifteen, not fifty", "confirm"], ["bob", "alice"], None, None),
        (["No, 15 minutes", "confirm"], ["alice", "bob"], None, None),
        (["confirm"], [None], None, None),
        (["cancel"], ["alice"], None, None),
        (["turn off the living room lights"], ["alice"], None, None),
        (["No, fifteen, not forty"], ["alice"], None, None),
        (["confirm"], ["alice"], "owner_reselected", None),
        (["confirm"], ["alice"], "owner_reselected_at_submit", None),
        (["confirm"], ["alice"], "expired", None),
        (["confirm"], ["alice"], "cancelled", None),
        (["confirm"], ["alice"], "readback_failed", None),
        (["No, fifteen, not fifty", "confirm"], ["alice"] * 2, "changed_readback_failed", None),
        ([], [], "off", 3000),
    ],
)
def test_voice_timer_review_before_canonical_admission(
    monkeypatch, answers, speakers, event, expected
):
    monkeypatch.setattr(
        voice_facade, "settings", SimpleNamespace(voice_corrections_enabled=event != "off")
    )
    owner = ("alice", "selection")
    monkeypatch.setattr(voice_loop, "get_desktop_owner_snapshot", lambda: owner)
    if event == "expired":
        monkeypatch.setattr(voice_loop, "_TIMER_REVIEW_SECONDS", 0.02)
    initial = "set a timer for fifty minutes"
    transcripts = iter([initial, *answers])
    identities = iter(["alice", *speakers])
    spoken = []
    submissions = []
    captures = 0

    async def record():
        nonlocal captures
        captures += 1
        if captures > 1 and event == "expired":
            await asyncio.sleep(0.2)
        if captures > 1 and event == "cancelled":
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return await _constant_frame()

    async def transcribe(_audio):
        nonlocal owner
        if captures > 1 and event == "owner_reselected":
            owner = ("alice", "new-selection")
        return next(transcripts)

    async def speak(text):
        if event == "readback_failed" or (
            event == "changed_readback_failed" and text.startswith("Changed the draft")
        ):
            raise TextToSpeechError("Synthetic audio failure")
        if not submissions:
            spoken.append(text)

    def on_state(state):
        nonlocal owner
        if state == "executing" and event == "owner_reselected_at_submit":
            owner = ("alice", "new-selection")

    class Assistant:
        async def generate_reply(self, transcript, *, voice_mode=False, active_user_id=None):
            submissions.append((transcript, voice_mode, active_user_id, current_turn_invocation()))
            return "Timer started"

    loop = voice_loop.VoiceLoop(
        Assistant(),
        wake_listener=DummyListener(),
        detection_source=_constant_frame,
        record_phrase=record,
        transcribe=transcribe,
        recognize_speaker=lambda audio: next(identities),
        speak=speak,
        speak_timer_review=speak,
        state_callback=on_state,
        post_interaction_cooldown=0,
        post_wake_preroll_seconds=0,
    )
    if event == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(loop.run(max_interactions=1))
    else:
        asyncio.run(loop.run(max_interactions=1))

    if expected is None:
        assert submissions == []
    else:
        [(transcript, voice_mode, user_id, invocation)] = submissions
        assert voice_mode and invocation.source == TurnSource.VOICE
        assert transcript == (initial if event == "off" else f"set a timer for {expected} seconds")
        assert user_id == (None if event == "off" else "alice")
        assert invocation.identity_resolution == (
            IdentityResolution.UNKNOWN if event == "off" else IdentityResolution.VOICE_RECOGNIZED
        )
    if expected in {900, 20}:
        assert "Changed the draft from 50 minutes to 15 minutes." in spoken[1]
    if expected == 20:
        assert "Changed the draft from 15 minutes to 20 seconds." in spoken[2]
    if event == "off":
        assert spoken == [] and captures == 1
    if event == "readback_failed":
        assert captures == 1
    if event == "changed_readback_failed":
        assert captures == 2


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        (["No, fifteen, not fifty", "confirm"], 900),
        (["No, fifteen, not 3000 seconds", "confirm"], 15),
        (["No, change that one"], None),
    ],
)
def test_reviewed_timer_uses_canonical_dispatch_and_preserves_existing_timer(
    tmp_path, monkeypatch, answers, expected
):
    from rex.capabilities.registry import CapabilityRegistry
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
    from rex.runtime.turn_engine import TurnEngine
    from rex.timekeeping.runtime import set_timekeeping_service, shutdown_timekeeping_runtime
    from rex.timekeeping.service import TimekeepingService
    from rex.tools.dispatcher import ToolDispatcher
    from rex.tools.registry import _build_default_registry
    from tests.test_us016_action_dispatcher import (
        _make_context,
        _make_dispatcher,
        _unhandled_intent,
    )

    monkeypatch.setattr(voice_facade, "settings", SimpleNamespace(voice_corrections_enabled=True))
    monkeypatch.setattr(voice_loop, "get_desktop_owner_snapshot", lambda: ("alice", "epoch"))
    monkeypatch.setattr("rex.timekeeping.tools.resolve_user_timezone", lambda owner: "UTC")
    service = TimekeepingService(tmp_path / "timekeeping.json")
    existing = service.create_timer("alice", 3000, name="existing")
    set_timekeeping_service(service)
    tools = ToolDispatcher(_build_default_registry(capability_registry=CapabilityRegistry()))
    dispatcher = _make_dispatcher(tool_dispatcher=tools)
    transcripts = iter(["set a fifty-minute timer", *answers])
    spoken = []

    async def transcribe(_audio):
        return next(transcripts)

    async def speak(text):
        spoken.append(text)
        if "draft" in text:
            assert len(service.list_timers("alice")) == 1

    class Assistant:
        async def generate_reply(self, transcript, *, voice_mode, active_user_id):
            turn = TurnContext.create(
                user_id=active_user_id,
                scope="user",
                source=TurnSource.VOICE,
                device_id=None,
                response_mode="voice",
                authorization=AuthorizationSnapshotRef("test-policy", "test-permissions"),
            )

            async def dispatch(events):
                return await dispatcher.dispatch(
                    _unhandled_intent(),
                    _make_context(),
                    transcript,
                    user_id=turn.user_id,
                    voice_mode=voice_mode,
                    turn_events=events,
                )

            result = await TurnEngine().execute_async(turn, dispatch)
            assert result.success
            return result.response

    loop = voice_loop.VoiceLoop(
        Assistant(),
        wake_listener=DummyListener(),
        detection_source=_constant_frame,
        record_phrase=_constant_frame,
        transcribe=transcribe,
        recognize_speaker=lambda audio: "alice",
        speak=speak,
        speak_timer_review=speak,
        post_interaction_cooldown=0,
        post_wake_preroll_seconds=0,
    )
    try:
        asyncio.run(loop.run(max_interactions=1))
        timers = service.list_timers("alice")
        created = [timer for timer in timers if timer.timer_id != existing.timer_id]
        assert [timer.original_duration_seconds for timer in created] == (
            [] if expected is None else [expected]
        )
        if expected is None:
            assert spoken[-1] == "Please repeat the full timer command."
        if expected == 15:
            assert spoken[1].startswith("Changed the draft from 50 minutes to 15 seconds.")
        assert service.get_timer(existing.timer_id, "alice") == existing
        assert service.list_timers("bob") == []
    finally:
        shutdown_timekeeping_runtime()
        set_timekeeping_service(None)


def test_core_proxy_checks_review_owner_before_sending():
    class Client:
        async def turn(self, *_args, **_kwargs):
            pytest.fail("The retired review reached Rex Core")

    proxy = CoreAssistantProxy(client=Client(), user_id="alice", user_resolver=lambda: "bob")
    with pytest.raises(CoreProtocolError, match="voice_owner_changed"):
        asyncio.run(proxy.generate_reply("set a timer for 15 seconds", active_user_id="alice"))


def test_required_readback_never_falls_back_to_console(monkeypatch, capsys):
    from rex.voice.tts import TextToSpeech

    tts = TextToSpeech.__new__(TextToSpeech)
    tts._provider = "stdout"
    tts._speaking = asyncio.Event()
    monkeypatch.setattr(tts, "_resolve_active_provider_chain", lambda: [("stdout", None)])
    line = "Timer draft for 15 minutes."
    with pytest.raises(TextToSpeechError):
        asyncio.run(tts.speak(line, require_exact_audio=True))
    assert line not in capsys.readouterr().out

    metrics = asyncio.run(tts.speak(line))
    assert metrics["path_used"] == "stdout"
    assert line in capsys.readouterr().out


def test_required_readback_rejects_shortened_audio(monkeypatch):
    from rex.voice.tts import TextToSpeech

    tts = TextToSpeech.__new__(TextToSpeech)
    monkeypatch.setattr(tts, "_clean_text", lambda text: "Please check the transcript.")
    with pytest.raises(TextToSpeechError, match="full audio readback"):
        asyncio.run(tts.speak("Changed the timer to 15 minutes.", require_exact_audio=True))


@pytest.mark.parametrize(
    ("transcript", "name", "seconds"),
    [
        ("set a fifty-minute timer", None, 3000),
        ("set a pasta timer for 10 minutes", "pasta", 600),
        ("Start a Pasta Sauce timer for ten minutes.", "pasta sauce", 600),
        ("set a pasta timer for 10 minutes on the kitchen speaker", None, None),
        ("set a pasta timer for 10 minutes and 5 seconds", None, None),
        ("set a fifteen timer for 10 minutes", None, None),
        ("set a remaining timer for 10 minutes", None, None),
        ("set a 2 timer for 10 minutes", None, None),
        ("set a very long pasta sauce timer for 10 minutes", None, None),
        ("set the timer for 10 minutes", None, None),
    ],
)
def test_review_parses_named_timer_drafts(transcript, name, seconds):
    draft = parse_timer_draft(transcript)
    assert (draft.duration.seconds if draft else None) == seconds
    assert (draft.name if draft else None) == name


@pytest.mark.parametrize(
    ("answer", "current", "expected"),
    [
        ("call it sauce", "pasta", "sauce"),
        ("No, call it pasta sauce", None, "pasta sauce"),
        ("No, sauce, not pasta", "pasta", "sauce"),
        ("No, sauce, not soup", "pasta", None),
        ("No, sauce, not pasta", None, None),
        ("No, sauce", "pasta", None),
        ("call it pasta", "pasta", None),
        ("call it fifteen minutes", "pasta", None),
        ("call it it", "pasta", None),
        ("No, fifteen, not fifty", None, None),
    ],
)
def test_name_correction_requires_an_explicit_name_slot(answer, current, expected):
    draft = parse_timer_draft(
        f"set a {current} timer for 50 minutes" if current else "set a timer for 50 minutes"
    )
    assert draft is not None and draft.name == current
    assert parse_timer_name_correction(answer, draft) == expected


@pytest.mark.parametrize(
    ("answers", "submitted", "readback"),
    [
        (
            ["call it sauce", "confirm"],
            "set a sauce timer for 600 seconds",
            "Changed the draft name from pasta to sauce.",
        ),
        (
            ["No, five, not ten", "confirm"],
            "set a pasta timer for 300 seconds",
            "Changed the draft from 10 minutes to 5 minutes.",
        ),
        (["No, sauce, not soup"], None, None),
        (
            ["call it sauce", "No, five, not ten", "confirm"],
            "set a sauce timer for 300 seconds",
            None,
        ),
    ],
)
def test_named_timer_review_submits_the_corrected_name(monkeypatch, answers, submitted, readback):
    monkeypatch.setattr(voice_facade, "settings", SimpleNamespace(voice_corrections_enabled=True))
    monkeypatch.setattr(voice_loop, "get_desktop_owner_snapshot", lambda: ("alice", "epoch"))
    transcripts = iter(["set a pasta timer for ten minutes", *answers])
    spoken = []
    submissions = []

    async def transcribe(_audio):
        return next(transcripts)

    async def speak(text):
        spoken.append(text)

    class Assistant:
        async def generate_reply(self, transcript, *, voice_mode=False, active_user_id=None):
            submissions.append((transcript, active_user_id))
            return "Timer started"

    loop = voice_loop.VoiceLoop(
        Assistant(),
        wake_listener=DummyListener(),
        detection_source=_constant_frame,
        record_phrase=_constant_frame,
        transcribe=transcribe,
        recognize_speaker=lambda audio: "alice",
        speak=speak,
        speak_timer_review=speak,
        post_interaction_cooldown=0,
        post_wake_preroll_seconds=0,
    )
    asyncio.run(loop.run(max_interactions=1))

    assert spoken[0].startswith("Timer draft named pasta for 10 minutes.")
    assert submissions == ([] if submitted is None else [(submitted, "alice")])
    if readback is not None:
        assert spoken[1].startswith(readback)
    if submitted is None:
        assert spoken[-1] == "Please repeat the full timer command."


@pytest.mark.parametrize(
    ("answers", "created_name"),
    [
        (["confirm"], None),
        (["call it sauce", "confirm"], "sauce"),
    ],
)
def test_reviewed_named_timer_requires_an_unused_name_at_admission(
    tmp_path, monkeypatch, answers, created_name
):
    from rex.capabilities.registry import CapabilityRegistry
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
    from rex.runtime.turn_engine import TurnEngine
    from rex.timekeeping.runtime import set_timekeeping_service, shutdown_timekeeping_runtime
    from rex.timekeeping.service import TimekeepingService
    from rex.tools.dispatcher import ToolDispatcher
    from rex.tools.registry import _build_default_registry
    from tests.test_us016_action_dispatcher import (
        _make_context,
        _make_dispatcher,
        _unhandled_intent,
    )

    monkeypatch.setattr(voice_facade, "settings", SimpleNamespace(voice_corrections_enabled=True))
    monkeypatch.setattr(voice_loop, "get_desktop_owner_snapshot", lambda: ("alice", "epoch"))
    monkeypatch.setattr("rex.timekeeping.tools.resolve_user_timezone", lambda owner: "UTC")
    service = TimekeepingService(tmp_path / "timekeeping.json")
    existing = service.create_timer("alice", 3000, name="Pasta")
    other_owner = service.create_timer("bob", 60, name="sauce")
    set_timekeeping_service(service)
    tools = ToolDispatcher(_build_default_registry(capability_registry=CapabilityRegistry()))
    outcomes = []
    dispatch_tool = tools.dispatch

    def record_dispatch(*args, **kwargs):
        result = dispatch_tool(*args, **kwargs)
        outcomes.append((result.success, result.error))
        return result

    monkeypatch.setattr(tools, "dispatch", record_dispatch)
    dispatcher = _make_dispatcher(tool_dispatcher=tools)
    transcripts = iter(["set a pasta timer for ten minutes", *answers])

    async def transcribe(_audio):
        return next(transcripts)

    async def speak(_text):
        return None

    class Assistant:
        async def generate_reply(self, transcript, *, voice_mode, active_user_id):
            turn = TurnContext.create(
                user_id=active_user_id,
                scope="user",
                source=TurnSource.VOICE,
                device_id=None,
                response_mode="voice",
                authorization=AuthorizationSnapshotRef("test-policy", "test-permissions"),
            )

            async def dispatch(events):
                return await dispatcher.dispatch(
                    _unhandled_intent(),
                    _make_context(),
                    transcript,
                    user_id=turn.user_id,
                    voice_mode=voice_mode,
                    turn_events=events,
                )

            result = await TurnEngine().execute_async(turn, dispatch)
            return result.response

    loop = voice_loop.VoiceLoop(
        Assistant(),
        wake_listener=DummyListener(),
        detection_source=_constant_frame,
        record_phrase=_constant_frame,
        transcribe=transcribe,
        recognize_speaker=lambda audio: "alice",
        speak=speak,
        speak_timer_review=speak,
        post_interaction_cooldown=0,
        post_wake_preroll_seconds=0,
    )
    try:
        asyncio.run(loop.run(max_interactions=1))
        created = [t for t in service.list_timers("alice") if t.timer_id != existing.timer_id]
        if created_name is None:
            assert created == []
            assert outcomes == [
                (
                    False,
                    "A timer with that name is already running or paused. "
                    "Choose a different name.",
                )
            ]
        else:
            [timer] = created
            assert (timer.name, timer.original_duration_seconds) == (created_name, 600)
            assert outcomes == [(True, None)]
        assert service.get_timer(existing.timer_id, "alice") == existing
        assert service.list_timers("bob") == [other_owner]
    finally:
        shutdown_timekeeping_runtime()
        set_timekeeping_service(None)


@pytest.mark.parametrize(
    ("transcript", "expected"),
    [
        ("cancel the pasta timer", TimerActionDraft("cancel", "pasta")),
        ("Stop my Pasta Sauce timer.", TimerActionDraft("cancel", "pasta sauce")),
        ("pause pasta timer", TimerActionDraft("pause", "pasta")),
        ("resume the pasta timer", TimerActionDraft("resume", "pasta")),
        (
            "add five minutes to the pasta timer",
            TimerActionDraft("adjust", "pasta", TimerDuration(5, "minute")),
        ),
        (
            "remove 30 seconds from the pasta timer",
            TimerActionDraft("adjust", "pasta", TimerDuration(30, "second"), subtract=True),
        ),
        ("subtract 5 minutes to the pasta timer", None),
        ("cancel the timer", None),
        ("cancel my timers", None),
        ("cancel the fifteen timer", None),
        ("cancel the pasta timer on the kitchen speaker", None),
        ("add 5 minutes and 3 seconds to the pasta timer", None),
        ("rename the pasta timer to sauce", None),
    ],
)
def test_review_parses_named_timer_actions(transcript, expected):
    assert parse_timer_action_draft(transcript) == expected


@pytest.mark.parametrize(
    ("draft", "answer", "expected", "change"),
    [
        (
            TimerActionDraft("cancel", "pasta"),
            "No, sauce, not pasta",
            TimerActionDraft("cancel", "sauce"),
            "Changed the timer from pasta to sauce.",
        ),
        (
            TimerActionDraft("adjust", "pasta", TimerDuration(5, "minute")),
            "No, ten, not five",
            TimerActionDraft("adjust", "pasta", TimerDuration(10, "minute")),
            "Changed the amount from 5 minutes to 10 minutes.",
        ),
        (TimerActionDraft("cancel", "pasta"), "call it sauce", None, None),
        (TimerActionDraft("cancel", "pasta"), "No, sauce", None, None),
        (TimerActionDraft("cancel", "pasta"), "No, sauce, not soup", None, None),
        (TimerActionDraft("cancel", "pasta"), "No, ten, not five", None, None),
        (TimerActionDraft("cancel", "pasta"), "No, the timer, not pasta", None, None),
    ],
)
def test_timer_action_corrections_change_one_cited_slot(draft, answer, expected, change):
    corrected = draft.correct(answer)
    assert corrected == (None if expected is None else (expected, change))


@pytest.mark.parametrize(
    ("transcript", "answers", "changed", "outcome"),
    [
        ("cancel the pasta timer", ["No, sauce, not pasta", "confirm"], "sauce", "canceled"),
        ("cancel the pasta timer", ["cancel"], None, None),
        ("cancel the pasta timer", ["call it sauce"], None, None),
        ("add five minutes to the pasta timer", ["No, ten, not five", "confirm"], "pasta", 600),
        ("pause the pasta timer", ["confirm"], "pasta", "paused"),
        ("cancel the soup timer", ["confirm"], None, "Multiple timers match"),
        ("cancel the rice timer", ["confirm"], None, "No matching timer"),
    ],
)
def test_reviewed_timer_action_dispatches_only_the_confirmed_owner_target(
    tmp_path, monkeypatch, transcript, answers, changed, outcome
):
    from rex.capabilities.registry import CapabilityRegistry
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
    from rex.runtime.turn_engine import TurnEngine
    from rex.timekeeping.runtime import set_timekeeping_service, shutdown_timekeeping_runtime
    from rex.timekeeping.service import TimekeepingService
    from rex.tools.dispatcher import ToolDispatcher
    from rex.tools.registry import _build_default_registry
    from tests.test_us016_action_dispatcher import (
        _make_context,
        _make_dispatcher,
        _unhandled_intent,
    )

    monkeypatch.setattr(voice_facade, "settings", SimpleNamespace(voice_corrections_enabled=True))
    monkeypatch.setattr(voice_loop, "get_desktop_owner_snapshot", lambda: ("alice", "epoch"))
    monkeypatch.setattr("rex.timekeeping.tools.resolve_user_timezone", lambda owner: "UTC")
    service = TimekeepingService(tmp_path / "timekeeping.json")
    alice = {name: service.create_timer("alice", 3000, name=name) for name in ("pasta", "sauce")}
    legacy = [service.create_timer("alice", 3000, name="soup") for _ in range(2)]
    bob = service.create_timer("bob", 3000, name="pasta")
    set_timekeeping_service(service)
    tools = ToolDispatcher(_build_default_registry(capability_registry=CapabilityRegistry()))
    outcomes = []
    dispatch_tool = tools.dispatch

    def record_dispatch(*args, **kwargs):
        result = dispatch_tool(*args, **kwargs)
        # An ambiguous reference is a structured refusal, so its reason is in detail.
        reason = result.error if result.success else (result.error or result.detail)
        outcomes.append((result.success, reason))
        return result

    monkeypatch.setattr(tools, "dispatch", record_dispatch)
    dispatcher = _make_dispatcher(tool_dispatcher=tools)
    transcripts = iter([transcript, *answers])
    spoken = []

    async def transcribe(_audio):
        return next(transcripts)

    async def speak(text):
        spoken.append(text)

    class Assistant:
        async def generate_reply(self, text, *, voice_mode, active_user_id):
            turn = TurnContext.create(
                user_id=active_user_id,
                scope="user",
                source=TurnSource.VOICE,
                device_id=None,
                response_mode="voice",
                authorization=AuthorizationSnapshotRef("test-policy", "test-permissions"),
            )

            async def dispatch(events):
                return await dispatcher.dispatch(
                    _unhandled_intent(),
                    _make_context(),
                    text,
                    user_id=turn.user_id,
                    voice_mode=voice_mode,
                    turn_events=events,
                )

            result = await TurnEngine().execute_async(turn, dispatch)
            return result.response

    loop = voice_loop.VoiceLoop(
        Assistant(),
        wake_listener=DummyListener(),
        detection_source=_constant_frame,
        record_phrase=_constant_frame,
        transcribe=transcribe,
        recognize_speaker=lambda audio: "alice",
        speak=speak,
        speak_timer_review=speak,
        post_interaction_cooldown=0,
        post_wake_preroll_seconds=0,
    )
    try:
        asyncio.run(loop.run(max_interactions=1))
        assert spoken[0].startswith(f"Timer request: {parse_timer_action_draft(transcript)}.")
        after = {
            timer.timer_id: timer for timer in service.list_timers("alice", include_inactive=True)
        }
        for name, before in alice.items():
            current = after[before.timer_id]
            if name != changed:
                assert current == before
            elif outcome == 600:
                assert (current.deadline_at - before.deadline_at).total_seconds() == 600
            else:
                assert current.status == outcome
        assert [after[timer.timer_id] for timer in legacy] == legacy
        assert service.get_timer(bob.timer_id, "bob") == bob
        if changed is None and isinstance(outcome, str):
            [(success, error)] = outcomes
            assert success is False and error.startswith(outcome)
        elif changed is None:
            assert outcomes == []
        else:
            assert outcomes == [(True, None)]
        if answers == ["cancel"]:
            assert spoken[-1] == "Timer request cancelled. No timer was changed."
    finally:
        shutdown_timekeeping_runtime()
        set_timekeeping_service(None)


class _WakeTwice:
    async def listen(self, source):
        for _ in range(2):
            yield await source()

    def stop(self):
        pass


@pytest.mark.parametrize(
    ("first", "second", "expect"),
    [
        # A correction after dispatch is a new request, never a rewrite of the action.
        (["set a fifty-minute timer", "confirm"], ["No, fifteen, not fifty"], "dispatched"),
        # Similar names resolve exactly: "pasta" never matches "pasta sauce".
        (["cancel the pasta timer", "confirm"], ["cancel"], "similar"),
    ],
)
def test_c7_acceptance_dispatched_and_similar_names(tmp_path, monkeypatch, first, second, expect):
    from rex.capabilities.registry import CapabilityRegistry
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
    from rex.runtime.turn_engine import TurnEngine
    from rex.timekeeping.runtime import set_timekeeping_service, shutdown_timekeeping_runtime
    from rex.timekeeping.service import TimekeepingService
    from rex.tools.dispatcher import ToolDispatcher
    from rex.tools.registry import _build_default_registry
    from tests.test_us016_action_dispatcher import (
        _make_context,
        _make_dispatcher,
        _unhandled_intent,
    )

    monkeypatch.setattr(voice_facade, "settings", SimpleNamespace(voice_corrections_enabled=True))
    monkeypatch.setattr(voice_loop, "get_desktop_owner_snapshot", lambda: ("alice", "epoch"))
    monkeypatch.setattr("rex.timekeeping.tools.resolve_user_timezone", lambda owner: "UTC")
    service = TimekeepingService(tmp_path / "timekeeping.json")
    pasta = service.create_timer("alice", 3000, name="pasta")
    sauce = service.create_timer("alice", 3000, name="pasta sauce")
    set_timekeeping_service(service)
    tools = ToolDispatcher(_build_default_registry(capability_registry=CapabilityRegistry()))
    tool_calls = []
    dispatch_tool = tools.dispatch

    def record_dispatch(name, *args, **kwargs):
        result = dispatch_tool(name, *args, **kwargs)
        tool_calls.append((name, result.success))
        return result

    monkeypatch.setattr(tools, "dispatch", record_dispatch)
    dispatcher = _make_dispatcher(tool_dispatcher=tools)
    transcripts = iter([*first, *second])
    submitted = []

    async def transcribe(_audio):
        return next(transcripts)

    async def speak(_text):
        return None

    class Assistant:
        async def generate_reply(self, text, *, voice_mode, active_user_id=None):
            submitted.append((text, active_user_id))
            turn = TurnContext.create(
                user_id="alice",
                scope="user",
                source=TurnSource.VOICE,
                device_id=None,
                response_mode="voice",
                authorization=AuthorizationSnapshotRef("test-policy", "test-permissions"),
            )

            async def dispatch(events):
                return await dispatcher.dispatch(
                    _unhandled_intent(),
                    _make_context(),
                    text,
                    user_id=turn.user_id,
                    voice_mode=voice_mode,
                    turn_events=events,
                )

            result = await TurnEngine().execute_async(turn, dispatch)
            return result.response

    loop = voice_loop.VoiceLoop(
        Assistant(),
        wake_listener=_WakeTwice(),
        detection_source=_constant_frame,
        record_phrase=_constant_frame,
        transcribe=transcribe,
        recognize_speaker=lambda audio: "alice",
        speak=speak,
        speak_timer_review=speak,
        post_interaction_cooldown=0,
        post_wake_preroll_seconds=0,
    )
    try:
        asyncio.run(loop.run(max_interactions=2))
        timers = {t.timer_id: t for t in service.list_timers("alice", include_inactive=True)}
        if expect == "dispatched":
            [created] = [t for t in timers.values() if t.name is None]
            assert created.original_duration_seconds == 3000
            assert created.status == "active"
            assert [t for t in timers.values() if t.name] == [pasta, sauce]
            assert submitted[0] == ("set a timer for 3000 seconds", "alice")
            assert submitted[1] == ("No, fifteen, not fifty", None)
            assert [call for call in tool_calls if call[0] == "timekeeping_manage"] == [
                ("timekeeping_manage", True)
            ]
        else:
            assert timers[pasta.timer_id].status == "canceled"
            assert timers[sauce.timer_id] == sauce
            assert submitted == [("cancel the pasta timer", "alice"), ("cancel", None)]
            assert tool_calls.count(("timekeeping_manage", True)) == 1
    finally:
        shutdown_timekeeping_runtime()
        set_timekeeping_service(None)
