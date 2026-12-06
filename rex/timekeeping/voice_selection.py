"""Private, short-lived state for a spoken choice between matching timers."""

from __future__ import annotations

import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from rex.identity import get_desktop_owner_snapshot

from .parser import TimerAction, TimerActionDraft, parse_timer_action_draft

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from .models import TimerRecord

_UNNAMED_TIMER_ACTION = re.compile(r"(pause|resume|cancel|stop) (?:the|my) timer")


def unnamed_timer_action(transcript: str) -> TimerAction | None:
    normalized = " ".join(transcript.lower().strip().rstrip(".?!").split())
    match = _UNNAMED_TIMER_ACTION.fullmatch(normalized)
    if match is None:
        return None
    return "cancel" if match[1] == "stop" else cast(TimerAction, match[1])


@dataclass(slots=True)
class VoiceTimerSelection:
    owner_snapshot: tuple[str, str]
    action: TimerAction
    deadline: float
    choices: dict[str, str] = field(default_factory=dict, init=False)
    question: str | None = field(default=None, init=False)
    selected: TimerActionDraft | None = field(default=None, init=False)

    def is_current(self, owner: str) -> bool:
        return (
            owner == self.owner_snapshot[0]
            and time.monotonic() < self.deadline
            and get_desktop_owner_snapshot() == self.owner_snapshot
        )

    def offer(self, records: Sequence[TimerRecord], question: str) -> None:
        if not self.is_current(self.owner_snapshot[0]) or not 2 <= len(records) <= 4:
            return
        choices: dict[str, str] = {}
        for record in records:
            if record.user_id != self.owner_snapshot[0]:
                return
            name = record.name.lower() if record.name else ""
            draft = parse_timer_action_draft(f"{self.action} the {name} timer")
            if draft is None or draft.name != name or name in choices:
                return
            choices[name] = record.timer_id
        self.choices = choices
        self.question = question

    def interpret(self, answer: str) -> TimerActionDraft | None:
        name = answer.lower().strip().rstrip(".?!").removeprefix("the ").removesuffix(" one")
        return TimerActionDraft(self.action, name) if name in self.choices else None


current_voice_timer_selection: ContextVar[VoiceTimerSelection | None] = ContextVar(
    "voice_timer_selection", default=None
)


@contextmanager
def voice_timer_selection(selection: VoiceTimerSelection | None) -> Iterator[None]:
    token = current_voice_timer_selection.set(selection)
    try:
        yield
    finally:
        current_voice_timer_selection.reset(token)
