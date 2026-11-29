"""
Scheduler setup helpers (moved from the now-shadowed rex/integrations.py).

This module is an internal implementation detail of rex.integrations.
Use rex.integrations.initialize_scheduler_system instead.
"""

from __future__ import annotations

import logging

from rex.email_service import get_email_service
from rex.openclaw.event_bus import Event, get_event_bus
from rex.proactivity.calendar_monitor import run_calendar_monitor
from rex.scheduler import ScheduledJob, get_scheduler

logger = logging.getLogger(__name__)


def setup_email_job() -> ScheduledJob:
    """Set up the default email checking job."""
    scheduler = get_scheduler()
    event_bus = get_event_bus()

    def check_email(job: ScheduledJob) -> None:
        """Check unread email per configured owner and publish scoped events.

        Each owner is processed in an isolated context: one owner's failure
        never falls through to another owner's account.  Private email
        fields are published only on the owner-scoped topic; the shared
        ``email.unread`` topic carries a safe envelope (count/user/account).
        """
        logger.info("Running scheduled email check")
        try:
            from rex.email_accounts import EmailAccountResolver

            owners = EmailAccountResolver.load().configured_user_ids()
        except Exception as exc:
            logger.error("Scheduled email owner lookup failed (%s)", type(exc).__name__)
            return
        if not owners:
            logger.debug("No email account owners configured; skipping scheduled email check")
            return

        try:
            email_service = get_email_service()
        except Exception as exc:
            logger.debug("Email service unavailable for scheduled check (%s)", type(exc).__name__)
            return

        for owner in owners:
            try:
                unread_emails = email_service.fetch_unread(limit=10, user_id=owner)
                if unread_emails:
                    for email in unread_emails:
                        email.category = email_service.categorize(email)
                    event_bus.publish(
                        Event(
                            event_type=f"email.unread.user.{owner}",
                            payload={
                                "count": len(unread_emails),
                                "user_id": owner,
                                "emails": [email.model_dump() for email in unread_emails],
                            },
                        )
                    )
                    event_bus.publish(
                        Event(
                            event_type="email.unread",
                            payload={"count": len(unread_emails), "user_id": owner},
                        )
                    )
                    logger.info("Published scheduled unread email event")
            except Exception as exc:
                logger.error("Scheduled unread email check failed (%s)", type(exc).__name__)

    scheduler.register_callback("check_email", check_email)
    job = scheduler.add_job(
        job_id="email_check",
        name="Check Email",
        schedule="interval:600",
        callback_name="check_email",
        enabled=True,
    )
    logger.info("Email check job registered")
    return job


def setup_calendar_job() -> ScheduledJob:
    """Set up the default calendar sync job."""
    scheduler = get_scheduler()
    scheduler.register_callback("sync_calendar", lambda _job: run_calendar_monitor())
    job = scheduler.add_job(
        job_id="calendar_sync",
        name="Sync Calendar",
        schedule="interval:3600",
        callback_name="sync_calendar",
        enabled=True,
    )
    logger.info("Calendar sync job registered")
    return job


def setup_default_event_handlers() -> None:
    """Set up default event bus handlers for logging."""
    from rex.openclaw.event_bridge import EventBridge

    event_bus = EventBridge()

    def log_email_event(event: Event) -> None:
        count = event.payload.get("count", 0)
        logger.info(f"Email event received: {count} unread email(s)")

    def log_calendar_event(event: Event) -> None:
        count = event.payload.get("count", 0)
        logger.info(f"Calendar event received: {count} upcoming event(s)")

    event_bus.subscribe("email.unread", log_email_event)
    event_bus.subscribe("calendar.update", log_calendar_event)
    logger.info("Default event handlers registered")


def _try_register_retention_jobs() -> None:
    """Register retention cleanup jobs from config when available."""
    try:
        from rex.config_manager import load_config
        from rex.retention import setup_retention_jobs

        raw_config = load_config()
        results = setup_retention_jobs(raw_config)
        if any(results.values()):
            logger.info("Retention cleanup jobs registered: %s", results)
        else:
            logger.debug("No retention cleanup jobs registered (check config)")
    except Exception as exc:
        logger.debug("Retention cleanup jobs setup skipped: %s", exc)


def initialize_scheduler_system(start_scheduler: bool = False) -> None:
    """
    Initialize the scheduler system with default jobs and event handlers.

    Args:
        start_scheduler: If True, start the scheduler background thread
    """
    logger.info("Initializing scheduler system")
    try:
        setup_email_job()
    except Exception as exc:
        logger.debug("Email job setup skipped: %s", exc)
    try:
        setup_calendar_job()
    except Exception as exc:
        logger.debug("Calendar job setup skipped: %s", exc)
    _try_register_retention_jobs()
    setup_default_event_handlers()
    if start_scheduler:
        scheduler = get_scheduler()
        scheduler.start()
        logger.info("Scheduler started")
    logger.info("Scheduler system initialized")


def shutdown_scheduler_system() -> None:
    """Shutdown the scheduler system."""
    logger.info("Shutting down scheduler system")
    scheduler = get_scheduler()
    scheduler.stop()
    logger.info("Scheduler stopped")
