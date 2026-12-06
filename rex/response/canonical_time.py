"""Canonical rendering of first-party local time results (F1).

A model paraphrase of a ``time_now`` result is not evidence that the
paraphrase matches the result: overlapping digits can restate the date as a
time or support an unrelated claim.  Rex therefore renders the answer itself
from the typed tool fields and delivers that bounded sentence instead of the
model's prose.  Every field is validated; anything inconsistent yields
``None`` so the caller falls back to the normal evidence gate.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

_LOCATION_LABEL = re.compile(r"^[A-Za-z][A-Za-z .,'()-]{0,79}$")


def _location_label(args: Mapping[str, Any]) -> str | None:
    location = args.get("location") if isinstance(args, Mapping) else None
    if not isinstance(location, str):
        return None
    label = " ".join(location.split())
    return label if _LOCATION_LABEL.match(label) else None


def render_time_result(args: Mapping[str, Any], result: Mapping[str, Any]) -> str | None:
    """Return one bounded sentence for a validated ``time_now`` result."""
    if not isinstance(result, Mapping) or "error" in result:
        return None
    local_time = result.get("local_time")
    date = result.get("date")
    timezone = result.get("timezone")
    if not (isinstance(local_time, str) and isinstance(date, str) and isinstance(timezone, str)):
        return None
    try:
        moment = datetime.strptime(local_time, "%Y-%m-%d %H:%M")
        ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError, TypeError):
        return None
    if moment.strftime("%Y-%m-%d") != date:
        return None
    clock = moment.strftime("%I:%M %p").lstrip("0")
    day = f"{moment.strftime('%A, %B')} {moment.day}, {moment.year}"
    label = _location_label(args)
    where = f" in {label} ({timezone})" if label else f" ({timezone})"
    return f"It is {clock} on {day}{where}."


def render_time_answer(observations: Iterable[Any]) -> str | None:
    """Render every successful ``time_now`` observation, or ``None``.

    ``observations`` are ``TextToolObservation`` records from the current
    turn.  If any recorded time result fails validation, nothing is rendered.
    """
    sentences: list[str] = []
    for observation in observations:
        if getattr(observation, "tool", None) != "time_now":
            continue
        sentence = render_time_result(
            getattr(observation, "args", {}), getattr(observation, "result", {})
        )
        if sentence is None:
            logger.warning(
                "Discarded an inconsistent time_now result",
                extra={"event": "canonical_time_result_invalid"},
            )
            return None
        if sentence not in sentences:
            sentences.append(sentence)
    return " ".join(sentences) if sentences else None


__all__ = ["render_time_answer", "render_time_result"]
