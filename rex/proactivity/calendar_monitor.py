"""Run the calendar callback with the existing unattended owner grants."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from rex.calendar_accounts import (
    DEFAULT_PROFILE,
    CalendarAccountDefinition,
    CalendarAccountResolver,
)
from rex.calendar_backends.https_feed import scheduled_https_origin
from rex.calendar_backends.ics_backend import (
    read_scheduled_ics_file,
    read_scheduled_ics_https,
    scheduled_ics_path,
)
from rex.calendar_service import CalendarEvent
from rex.notification import Notifier
from rex.proactivity.unattended import UnattendedAuthority, UnattendedKind, UnattendedTicket
from rex.scheduler import CALENDAR_MONITOR_JOB_ID, ScheduledJob, ScheduledJobInterrupted, Scheduler

logger = logging.getLogger(__name__)
CALENDAR_MONITOR_INTERVAL_SECONDS = 300
CalendarReview = Callable[[str, list[CalendarEvent], datetime, Callable[[], bool]], None]
CalendarAgentPoll = Callable[
    [UnattendedTicket, list[tuple[str, datetime]], Callable[[], bool]], None
]


def calendar_consent_binding(
    owner: str, definition: CalendarAccountDefinition | None
) -> str | None:
    """Identify the exact named-owner ICS account eligible for review."""
    if (
        owner == DEFAULT_PROFILE
        or definition is None
        or definition.provider != "ics"
        or definition.legacy
    ):
        return None
    try:
        calendar_consent_source(definition.ics_source)
    except (OSError, ValueError):
        return None
    binding = json.dumps([owner, definition.id, definition.ics_source]).encode("ascii")
    return hashlib.sha256(binding).hexdigest()


def calendar_consent_source(source: str) -> tuple[str, str]:
    """Project the source for native review without disclosing a private URL."""
    if source.lower().startswith("https:"):
        return "https", scheduled_https_origin(source)
    scheduled_ics_path(source)
    return "local", source


def install_resident_calendar_monitor(
    scheduler: Scheduler,
    *,
    is_stopping: Callable[[], bool],
    record_review: CalendarReview | None = None,
    run_agent: CalendarAgentPoll | None = None,
) -> None:
    """Register the built-in poll once, preserving a persisted schedule and pause."""
    with scheduler.store_transaction():
        if scheduler.get_job(CALENDAR_MONITOR_JOB_ID) is None:
            scheduler.add_job(
                job_id=CALENDAR_MONITOR_JOB_ID,
                name="Resident calendar notices",
                schedule=f"interval:{CALENDAR_MONITOR_INTERVAL_SECONDS}",
                callback_name=CALENDAR_MONITOR_JOB_ID,
            )

    def poll(occurrence: ScheduledJob) -> None:
        def poll_ended() -> bool:
            return is_stopping() or scheduler.get_job(occurrence.job_id) != occurrence

        def review_current() -> bool:
            return (
                not is_stopping()
                and scheduler.resident_registration_is_current(occurrence)
                and not is_stopping()
            )

        run_calendar_monitor(
            is_stopping=poll_ended,
            resident=True,
            record_review=record_review,
            review_current=review_current,
            run_agent=run_agent,
            agent_poll_current=lambda: (
                not is_stopping() and scheduler.calendar_poll_is_current(occurrence)
            ),
        )
        if poll_ended():
            raise ScheduledJobInterrupted()

    scheduler.register_callback(CALENDAR_MONITOR_JOB_ID, poll)


def run_calendar_monitor(
    *,
    is_stopping: Callable[[], bool] = lambda: False,
    resident: bool = False,
    record_review: CalendarReview | None = None,
    review_current: Callable[[], bool] = lambda: False,
    run_agent: CalendarAgentPoll | None = None,
    agent_poll_current: Callable[[], bool] = lambda: False,
) -> None:
    """Read configured owner calendars and save eligible private Inbox notices."""
    if is_stopping():
        return
    try:
        resolver = CalendarAccountResolver.load()
        owners = resolver.configured_user_ids()
    except Exception as exc:
        logger.warning("Scheduled calendar configuration is unavailable (%s)", type(exc).__name__)
        return

    authority = UnattendedAuthority()
    for owner in owners:
        if is_stopping():
            return
        if owner == DEFAULT_PROFILE:
            continue
        try:
            _poll_owner(
                owner,
                resolver,
                authority,
                is_stopping=is_stopping,
                resident=resident,
                record_review=record_review if resident else None,
                review_current=review_current,
                run_agent=run_agent if resident else None,
                agent_poll_current=agent_poll_current,
            )
        except Exception as exc:
            logger.warning("Scheduled calendar check failed (%s)", type(exc).__name__)


def _poll_owner(
    owner: str,
    resolver: CalendarAccountResolver,
    authority: UnattendedAuthority,
    *,
    is_stopping: Callable[[], bool],
    resident: bool,
    record_review: CalendarReview | None,
    review_current: Callable[[], bool],
    run_agent: CalendarAgentPoll | None,
    agent_poll_current: Callable[[], bool],
) -> None:
    definition = resolver.resolve_account(owner)
    binding = calendar_consent_binding(owner, definition)
    if definition is None or binding is None:
        return
    https = definition.ics_source.lower().startswith("https:")
    if https and not resident:
        return

    _, monitor = authority.admit_calendar(owner, UnattendedKind.MONITOR, binding)
    if monitor is None:
        return
    _, notify = authority.admit_calendar(owner, UnattendedKind.NOTIFY, binding)

    def source_matches() -> bool:
        return CalendarAccountResolver.load().resolve_account(owner) == definition

    def source_current(is_current: Callable[[], bool]) -> bool:
        return (
            is_current()
            and source_matches()
            and is_current()
            and authority.recheck(monitor).allowed
            and is_current()
            and source_matches()
            and is_current()
        )

    def may_read() -> bool:
        return source_current(lambda: not is_stopping())

    if not may_read():
        return
    read_feed = read_scheduled_ics_https if https else read_scheduled_ics_file
    observed_at = datetime.now(UTC)
    events = read_feed(definition.ics_source, may_read=may_read)
    if record_review is not None:
        try:
            if may_read():
                record_review(
                    owner,
                    events,
                    observed_at,
                    lambda: source_current(review_current),
                )
        except Exception as exc:
            logger.debug("Calendar review unavailable (%s)", type(exc).__name__)
    if run_agent is not None and events:

        def agent_source_current() -> bool:
            return agent_poll_current() and source_matches() and agent_poll_current()

        try:
            if agent_source_current():
                run_agent(
                    monitor,
                    [(event.event_id, event.start_time) for event in events if not event.all_day],
                    agent_source_current,
                )
        except Exception as exc:
            logger.warning("Calendar agent check failed (%s)", type(exc).__name__)
    if notify is None or not events:
        return

    def may_publish() -> bool:
        return (
            not is_stopping()
            and source_matches()
            and authority.can_publish_calendar_notice(monitor, notify)
            and source_matches()
            and not is_stopping()
        )

    Notifier.record_calendar_inbox(
        owner,
        definition.id,
        [
            {
                "event_id": event.event_id,
                "title": event.title,
                "start_time": event.start_time.isoformat(),
            }
            for event in events
        ],
        may_publish=may_publish,
    )
