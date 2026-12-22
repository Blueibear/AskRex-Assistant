import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, time, timedelta
from functools import partial
from threading import Event
from unittest.mock import Mock

import pytest

from rex import notification, services
from rex.calendar_accounts import CalendarAccountResolver
from rex.integrations import _setup
from rex.notifications.models import NotificationStore
from rex.proactivity import calendar_monitor
from rex.proactivity.unattended import (
    QuietHours,
    UnattendedAuthority,
    UnattendedGrantStore,
    UnattendedKind,
)
from rex.scheduler import CALENDAR_MONITOR_JOB_ID, Scheduler


@pytest.fixture
def calendar_monitor_setup(tmp_path, monkeypatch):
    now = datetime(2030, 1, 5, 12, tzinfo=UTC)
    feed = tmp_path.resolve() / "test.ics"
    feed.write_text(
        "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:fixture-event\n"
        "DTSTART:20300105T121000Z\nDTEND:20300105T123000Z\n"
        "SUMMARY:Fixture appointment\nDESCRIPTION:private detail\nEND:VEVENT\nEND:VCALENDAR\n",
        encoding="utf-8",
    )
    raw = {
        "calendar": {
            "accounts": [
                {"id": "alice-cal", "provider": "ics", "ics": {"source": str(feed)}},
                {
                    "id": "bob-cal",
                    "provider": "ics",
                    "ics": {"source": "https://example.invalid/feed.ics"},
                },
            ]
        },
        "users": {
            "alice": {"calendar_accounts": [{"account_id": "alice-cal"}]},
            "bob": {"calendar_accounts": [{"account_id": "bob-cal"}]},
        },
    }
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path / "grants"), clock=lambda: now)
    monkeypatch.setattr(calendar_monitor, "UnattendedAuthority", lambda: authority)
    monkeypatch.setattr(
        CalendarAccountResolver,
        "load",
        classmethod(lambda _: CalendarAccountResolver.from_raw_config(raw)),
    )
    monkeypatch.setattr(notification, "_utc_now", lambda: now)
    inbox_path = tmp_path / "inbox.sqlite"

    def inbox(owner):
        return NotificationStore(inbox_path, owner_user_id=owner)

    monkeypatch.setattr(
        notification, "NotificationStore", lambda *, owner_user_id: inbox(owner_user_id)
    )
    return authority, raw, inbox


def _grant(authority, kind, *, owner="alice", channel=None):
    definition = CalendarAccountResolver.load().resolve_account(owner)
    binding = calendar_monitor.calendar_consent_binding(owner, definition)
    work = UnattendedKind(kind)
    if binding is not None and (channel is None or channel == "mobile"):
        authority.set_calendar_consent(
            owner_user_id=owner,
            actor_user_id=owner,
            kind=work,
            binding_digest=binding,
            allowed=True,
            require_current_consent=lambda: None,
        )
        _, ticket = authority.admit_calendar(owner, work, binding)
        assert ticket is not None
        return ticket
    return authority.grant(
        owner_user_id=owner,
        actor_user_id=owner,
        kind=kind,
        source="calendar",
        channel=channel,
        lifetime=timedelta(hours=1),
    )


def test_calendar_permission_cannot_follow_a_replaced_feed(calendar_monitor_setup, monkeypatch):
    from pathlib import Path

    authority, raw, inbox = calendar_monitor_setup
    _grant(authority, "monitor")
    _grant(authority, "notify", channel="mobile")
    feed = Path(raw["calendar"]["accounts"][0]["ics"]["source"])
    replacement = feed.with_name("replacement.ics")
    replacement.write_bytes(feed.read_bytes())
    raw["calendar"]["accounts"][0]["ics"]["source"] = str(replacement)
    authority.grant(
        owner_user_id="alice",
        actor_user_id="alice",
        kind="monitor",
        source="calendar",
        lifetime=timedelta(hours=1),
    )
    read = Mock(wraps=calendar_monitor.read_scheduled_ics_file)
    monkeypatch.setattr(calendar_monitor, "read_scheduled_ics_file", read)
    calendar_monitor.run_calendar_monitor()
    read.assert_not_called()
    _grant(authority, "monitor")
    calendar_monitor.run_calendar_monitor()
    read.assert_called_once()
    assert inbox("alice").get_unread() == []
    _grant(authority, "notify", channel="mobile")
    calendar_monitor.run_calendar_monitor()
    assert len(inbox("alice").get_unread()) == 1


def test_existing_scheduler_callback_requires_a_monitor_grant(calendar_monitor_setup, monkeypatch):
    authority, _, inbox = calendar_monitor_setup
    scheduler = Mock()
    monkeypatch.setattr(_setup, "get_scheduler", lambda: scheduler)
    read = Mock(wraps=calendar_monitor.read_scheduled_ics_file)
    monkeypatch.setattr(calendar_monitor, "read_scheduled_ics_file", read)
    _setup.setup_calendar_job()
    callback = scheduler.register_callback.call_args.args[1]

    _grant(authority, "notify", channel="mobile")
    callback(Mock())
    read.assert_not_called()
    assert inbox("alice").get_unread() == []

    _grant(authority, "monitor")
    callback(Mock())
    callback(Mock())
    assert read.call_count == 2
    (notice,) = inbox("alice").get_unread()
    assert "Fixture appointment" in notice.body
    assert "private detail" not in notice.body
    assert inbox("bob").get_unread() == []


@pytest.mark.parametrize("gate", ["recheck", "can_publish_calendar_notice"])
def test_feed_replacement_during_authority_read_retires_poll(
    calendar_monitor_setup, monkeypatch, gate
):
    authority, raw, inbox = calendar_monitor_setup
    _grant(authority, "monitor")
    _grant(authority, "notify", channel="mobile")
    source = raw["calendar"]["accounts"][0]["ics"]
    original = source["source"]
    check = getattr(authority, gate)
    in_inbox_write = False

    def mark_inbox_write(store, *args, **kwargs):
        nonlocal in_inbox_write
        in_inbox_write = True
        return add(store, *args, **kwargs)

    def replace_feed(*tickets):
        result = check(*tickets)
        if gate == "recheck" or in_inbox_write:
            source["source"] = original + ".replacement.ics"
        return result

    add = NotificationStore.add
    read = Mock(wraps=calendar_monitor.read_scheduled_ics_file)
    monkeypatch.setattr(calendar_monitor, "read_scheduled_ics_file", read)
    with monkeypatch.context() as patch:
        patch.setattr(NotificationStore, "add", mark_inbox_write)
        patch.setattr(authority, gate, replace_feed)
        calendar_monitor.run_calendar_monitor()

    assert source["source"] != original
    assert read.call_count == (0 if gate == "recheck" else 1)
    assert inbox("alice").get_unread() == []

    source["source"] = original
    calendar_monitor.run_calendar_monitor()
    assert len(inbox("alice").get_unread()) == 1


def test_legacy_calendar_callback_does_not_authorize_https(calendar_monitor_setup, monkeypatch):
    authority, _, inbox = calendar_monitor_setup
    _grant(authority, "monitor")
    _grant(authority, "monitor", owner="bob")
    _grant(authority, "notify", owner="bob", channel="mobile")
    _grant(authority, "notify", channel="desktop")
    request = Mock(side_effect=AssertionError("HTTPS requires a resident occurrence"))
    monkeypatch.setattr(calendar_monitor, "read_scheduled_ics_https", request)
    calendar_monitor.run_calendar_monitor()
    request.assert_not_called()
    assert inbox("alice").get_unread() == inbox("bob").get_unread() == []


def test_resident_https_reads_the_reviewed_feed_and_requires_separate_inbox_consent(
    calendar_monitor_setup, tmp_path, monkeypatch
):
    from pathlib import Path

    from rex.calendar_backends import ics_backend

    authority, raw, inbox = calendar_monitor_setup
    original = raw["calendar"]["accounts"][1]["ics"]["source"]
    content = Path(raw["calendar"]["accounts"][0]["ics"]["source"]).read_bytes()

    def fetch(source, timeout, limit, *, may_read):
        assert source == original and timeout == 15 and limit == 4 * 1024 * 1024
        assert may_read()
        return content

    request = Mock(side_effect=fetch)
    monkeypatch.setattr(ics_backend, "read_https_feed", request)
    now = datetime(2030, 1, 5, 12, tzinfo=UTC)
    scheduler = Scheduler(tmp_path / "scheduler.json", now_func=lambda: now)
    calendar_monitor.install_resident_calendar_monitor(scheduler, is_stopping=lambda: False)

    def run_next():
        nonlocal now
        now = scheduler.get_job(CALENDAR_MONITOR_JOB_ID).next_run
        assert scheduler.run_due_jobs(owner_automation_only=True) == [CALENDAR_MONITOR_JOB_ID]

    run_next()
    request.assert_not_called()
    _grant(authority, "monitor", owner="bob")
    run_next()
    request.assert_called_once()
    assert inbox("bob").get_unread() == []
    _grant(authority, "notify", owner="bob", channel="mobile")
    run_next()
    (notice,) = inbox("bob").get_unread()
    assert "Fixture appointment" in notice.body
    assert "private detail" not in notice.body
    assert inbox("alice").get_unread() == []
    raw["calendar"]["accounts"][1]["ics"]["source"] = original + "?changed=1"
    run_next()
    assert request.call_count == 2


@pytest.mark.parametrize(
    "before, after",
    [
        ("UID:fixture-event\n", ""),
        ("UID:fixture-event", "UID-ALIAS:fixture-event"),
        ("DTSTART:20300105T121000Z", "DTSTART:20300105T121000"),
        ("DTSTART:20300105T121000Z", "DTSTART:203015T121000Z"),
        ("DTSTART:20300105T121000Z", "DTSTART;TZID=America/Chicago:20300105T121000"),
        ("DTSTART:20300105T121000Z", "DTSTART;VALUE=DATE:20300105T121000Z"),
        ("DTSTART:20300105T121000Z", "DTSTART;VALUE=DATE-TIME;VALUE=DATE:20300105T121000Z"),
        ("UID:fixture-event", "UID:other-event\nUID:fixture-event"),
        ("UID:fixture-event", "UID:fixture-event\nUID:fixture-event"),
        ("DTSTART:20300105T121000Z", "DTSTART:20300105T121100Z\nDTSTART:20300105T121000Z"),
        ("END:VEVENT", "STATUS:CANCELLED\nEND:VEVENT"),
        ("END:VEVENT", "STATUS:CANCELLED\nstatus:CONFIRMED\nEND:VEVENT"),
        ("VERSION:2.0", "VERSION:2.0\nMETHOD:CANCEL"),
        ("VERSION:2.0", "VERSION:2.0\nmethod;X-FEED=fixture:cancel"),
        ("VERSION:2.0", 'VERSION:2.0\nMETHOD;X-FEED="fixture:source":CANCEL'),
        (
            "END:VEVENT",
            "STATUS:CANCELLED\nBEGIN:VALARM\nSTATUS:CONFIRMED\nEND:VALARM\nEND:VEVENT",
        ),
        ("END:VEVENT", "RRULE:FREQ=DAILY\nEND:VEVENT"),
    ],
)
def test_scheduled_notice_requires_a_stable_utc_occurrence(calendar_monitor_setup, before, after):
    from pathlib import Path

    authority, raw, inbox = calendar_monitor_setup
    feed = Path(raw["calendar"]["accounts"][0]["ics"]["source"])
    content = feed.read_text(encoding="utf-8")
    assert before in content
    feed.write_text(content.replace(before, after), encoding="utf-8")
    _grant(authority, "monitor")
    _grant(authority, "notify", channel="mobile")
    calendar_monitor.run_calendar_monitor()
    calendar_monitor.run_calendar_monitor()
    assert inbox("alice").get_unread() == []


@pytest.mark.parametrize(
    "repeated_event",
    [
        "SUMMARY:Original appointment\nDTSTART:20300105T121000Z\n",
        "SUMMARY:Moved appointment\nDTSTART:20300105T121500Z\n",
        "STATUS:CANCELLED\n",
        "UID:conflicting-id\nSTATUS:CANCELLED\n",
    ],
)
def test_unattended_parse_refuses_repeated_uid_and_keeps_other_events(repeated_event):
    from rex.calendar_backends.ics_parser import parse_ics

    original = (
        "BEGIN:VEVENT\nUID:original\nSUMMARY:Original appointment\nDTSTART:20300105T121000Z\n"
    )
    other = "BEGIN:VEVENT\nUID:unrelated\nSUMMARY:Unrelated appointment\nDTSTART:20300105T122000Z\n"
    content = (
        "BEGIN:VCALENDAR\nVERSION:2.0\n"
        f"{original}END:VEVENT\n"
        f"BEGIN:VEVENT\nUID:original\n{repeated_event}END:VEVENT\n"
        f"{other}END:VEVENT\nEND:VCALENDAR\n"
    )

    assert [event.event_id for event in parse_ics(content, for_notifications=True)] == ["unrelated"]
    assert parse_ics(content)[0].event_id == "original"


def test_unattended_parse_accepts_explicit_utc_date_time():
    from rex.calendar_backends.ics_parser import parse_ics

    content = (
        "BEGIN:VEVENT\nUID:fixture-event\nSUMMARY:Fixture\n"
        "dtstart;value=date-time:20300105T121000Z\nEND:VEVENT"
    )
    (event,) = parse_ics(content, for_notifications=True)
    assert event.start_time == datetime(2030, 1, 5, 12, 10, tzinfo=UTC)
    assert parse_ics(content) == [event]


def test_unattended_parse_ignores_alarm_description():
    from rex.calendar_backends.ics_parser import parse_ics

    content = (
        "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:appointment\n"
        "DTSTART:20300105T121000Z\nSUMMARY:Appointment\nDESCRIPTION:Event description\n"
        "BEGIN:VALARM\nACTION:DISPLAY\nTRIGGER:-PT5M\nDESCRIPTION:Alarm text\nEND:VALARM\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )

    (event,) = parse_ics(content, for_notifications=True)
    assert event.description == "Event description"


def test_invalid_calendar_start_does_not_log_feed_content(caplog):
    from rex.calendar_backends.ics_parser import parse_ics

    assert (
        parse_ics("BEGIN:VEVENT\nSUMMARY:Fixture\nDTSTART:private-calendar-canary\nEND:VEVENT")
        == []
    )
    assert "invalid start time" in caplog.text
    assert "private-calendar-canary" not in caplog.text


@pytest.mark.parametrize("change", ["monitor", "notify", "replacement", "quiet-hours"])
def test_authority_or_feed_change_during_read_withholds_notice(
    calendar_monitor_setup, monkeypatch, change
):
    authority, raw, inbox = calendar_monitor_setup
    monitor = _grant(authority, "monitor")
    notify = _grant(authority, "notify", channel="mobile")
    read = calendar_monitor.read_scheduled_ics_file

    def read_and_change(source, *, may_read):
        events = read(source, may_read=may_read)
        assert events
        if change == "replacement":
            raw["calendar"]["accounts"][0]["ics"]["source"] += ".replacement"
        elif change == "quiet-hours":
            authority.set_quiet_hours(
                owner_user_id="alice",
                actor_user_id="alice",
                quiet_hours=QuietHours(time(11), time(13), "UTC"),
            )
        else:
            grant = monitor if change == "monitor" else notify
            authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id)
        return events

    monkeypatch.setattr(calendar_monitor, "read_scheduled_ics_file", read_and_change)
    calendar_monitor.run_calendar_monitor()
    assert inbox("alice").get_unread() == []


@pytest.mark.parametrize("expiring_grant", ["monitor", "notify"])
def test_calendar_grant_expiry_during_final_source_check_withholds_notice(
    calendar_monitor_setup, monkeypatch, expiring_grant
):
    authority, _, inbox = calendar_monitor_setup
    now = authority._now()
    current_time = now - timedelta(minutes=1)
    monkeypatch.setattr(authority, "_clock", lambda: current_time)
    first = _grant(authority, expiring_grant)
    current_time = now
    _grant(authority, "monitor" if expiring_grant == "notify" else "notify")
    expires_at = next(
        grant.expires_at
        for grant in authority._store.load("alice").grants
        if grant.grant_id == first.grant_id
    )

    load = CalendarAccountResolver.load
    record = notification.Notifier._record_inbox_notice
    final_source_checks = 0

    def advance_after_source_lookup(cls):
        nonlocal current_time, final_source_checks
        resolver = load()
        current_time = expires_at
        final_source_checks += 1
        return resolver

    def record_at_expiry(*args, **kwargs):
        monkeypatch.setattr(
            CalendarAccountResolver, "load", classmethod(advance_after_source_lookup)
        )
        return record(*args, **kwargs)

    monkeypatch.setattr(
        notification.Notifier, "_record_inbox_notice", staticmethod(record_at_expiry)
    )
    calendar_monitor.run_calendar_monitor()
    assert final_source_checks > 0
    assert inbox("alice").get_unread() == []


@pytest.mark.parametrize("blocking_transaction", ["reader", "writer"])
def test_revocation_while_waiting_for_inbox_write_lock(
    calendar_monitor_setup, monkeypatch, blocking_transaction
):
    authority, _, inbox = calendar_monitor_setup
    _grant(authority, "monitor")
    notify = _grant(authority, "notify", channel="mobile")
    owner_inbox = inbox("alice")
    connect = owner_inbox._connect
    writer_waiting = Event()

    @contextmanager
    def traced_connect():
        with connect() as connection:

            def trace(statement):
                if statement.strip().startswith(("BEGIN EXCLUSIVE", "INSERT INTO notifications")):
                    writer_waiting.set()

            connection.set_trace_callback(trace)
            yield connection

    monkeypatch.setattr(owner_inbox, "_connect", traced_connect)
    monkeypatch.setattr(notification, "NotificationStore", lambda *, owner_user_id: owner_inbox)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with connect() as blocker:
            if blocking_transaction == "reader":
                blocker.execute("BEGIN")
                blocker.execute("SELECT 1 FROM notifications").fetchall()
            else:
                blocker.execute("BEGIN IMMEDIATE")
            poll = pool.submit(calendar_monitor.run_calendar_monitor)
            assert writer_waiting.wait(timeout=3)
            authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=notify.grant_id)
        poll.result(timeout=5)

    assert owner_inbox.get_unread() == []
    _grant(authority, "notify", channel="mobile")
    calendar_monitor.run_calendar_monitor()
    assert len(owner_inbox.get_unread()) == 1


def test_application_scheduler_uses_the_same_callback(tmp_path, monkeypatch):
    callback = Mock()
    monkeypatch.setattr(services, "run_calendar_monitor", callback)
    monkeypatch.setattr(services, "_SERVICES", None)
    monkeypatch.setattr(services, "set_scheduler", Mock())
    monkeypatch.setattr(services.Notifier, "setup_event_subscriptions", Mock())
    app = services.initialize_services(storage_path=tmp_path / "scheduler.json")
    job = app.scheduler.find_job_by_name("Calendar sync")
    assert job is not None
    assert app.scheduler.run_job(job.job_id, manual=True)
    callback.assert_called_once_with()


def test_resident_calendar_runs_only_the_preset_poll_and_preserves_its_schedule(
    calendar_monitor_setup, tmp_path
):
    authority, _, inbox = calendar_monitor_setup
    now = datetime(2030, 1, 5, 12, tzinfo=UTC)
    path = tmp_path / "scheduler.json"
    scheduler = Scheduler(path, now_func=lambda: now)
    calendar_monitor.install_resident_calendar_monitor(scheduler, is_stopping=lambda: False)
    first_run = now + timedelta(minutes=5)
    assert scheduler.get_job(CALENDAR_MONITOR_JOB_ID).next_run == first_run

    now += timedelta(minutes=3)
    restarted = Scheduler(path, now_func=lambda: now)
    calendar_monitor.install_resident_calendar_monitor(restarted, is_stopping=lambda: False)
    assert restarted.get_job(CALENDAR_MONITOR_JOB_ID).next_run == first_run
    assert restarted.run_due_jobs(owner_automation_only=True) == []

    restarted.add_job(
        job_id="wrong-calendar-id",
        schedule="interval:60",
        callback_name=CALENDAR_MONITOR_JOB_ID,
    )
    _grant(authority, "monitor")
    _grant(authority, "notify", channel="mobile")
    now = first_run
    assert not restarted.run_job(CALENDAR_MONITOR_JOB_ID, force=True)
    assert not restarted.run_job("wrong-calendar-id", force=True)
    assert restarted.run_due_jobs(owner_automation_only=True) == [CALENDAR_MONITOR_JOB_ID]
    assert len(inbox("alice").get_unread()) == 1
    assert inbox("bob").get_unread() == []

    restarted.update_job(CALENDAR_MONITOR_JOB_ID, enabled=False)
    calendar_monitor.install_resident_calendar_monitor(restarted, is_stopping=lambda: False)
    assert not restarted.get_job(CALENDAR_MONITOR_JOB_ID).enabled


def _calendar_recovery_store(retire, revoke_monitor, pause_during_workspace_check, recovery_reads):
    from rex.agents.run import AgentRunStore

    class Runs(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:
                if retire in {"recovery_lock", "definition_during_recovery", "unsupported_policy"}:

                    def trace(statement):
                        if statement == "BEGIN IMMEDIATE":
                            if retire == "recovery_lock":
                                revoke_monitor()
                            elif retire == "definition_during_recovery":
                                pause_during_workspace_check.set()
                        if "SELECT run_id, holder_id FROM agent_runs" in statement:
                            recovery_reads.append(statement)

                    db.set_trace_callback(trace)
                yield db

    return Runs


def _retire_calendar_authority(
    monkeypatch,
    retire,
    runtime,
    definition,
    revoke_monitor,
    lookups,
    set_workspace,
    workspace_renewed,
):
    if retire == "workspace_renewed_before_admission":
        invoke = runtime.invoke_calendar_monitor

        async def renew_then_invoke(*args, **kwargs):
            if not workspace_renewed.is_set():
                set_workspace(False)
                set_workspace(True)
                workspace_renewed.set()
            return await invoke(*args, **kwargs)

        monkeypatch.setattr(runtime, "invoke_calendar_monitor", renew_then_invoke)
    if retire == "recovery":
        reconcile = runtime.reconcile_interrupted

        def reconcile_then_revoke(owner, *, workspace_scope, require_current):
            assert workspace_scope == definition.workspace_scope
            reconcile(owner, workspace_scope=workspace_scope, require_current=require_current)
            revoke_monitor()

        monkeypatch.setattr(runtime, "reconcile_interrupted", reconcile_then_revoke)
    if retire in {"recovery", "claim_lookup"}:

        def lookup(occurrence, **_scope):
            lookups.append(occurrence)
            if retire == "claim_lookup" and len(lookups) == 1:
                revoke_monitor()
            return True

        monkeypatch.setattr(runtime, "monitor_was_claimed", lookup)


def _install_calendar_poll(scheduler, monitors, retire, source):
    on_events = partial(monitors.run_calendar_events, asyncio.get_running_loop())

    def poll_agent(*args):
        if retire == "feed":
            source["source"] += ".replacement.ics"
        if retire == "registration":
            scheduler.update_job(CALENDAR_MONITOR_JOB_ID, enabled=False)
        on_events(*args)

    calendar_monitor.install_resident_calendar_monitor(
        scheduler, is_stopping=lambda: False, run_agent=poll_agent
    )
    return scheduler


@pytest.mark.parametrize(
    "retire",
    [
        None,
        "feed",
        "registration",
        "resume",
        "recovery",
        "recovery_lock",
        "definition_during_recovery",
        "claim_lookup",
        "workspace_renewed_before_admission",
        "unsupported_policy",
    ],
)
def test_resident_calendar_dispatch_replay_and_retirement(
    calendar_monitor_setup, tmp_path, monkeypatch, retire
):
    from pathlib import Path

    from rex import permissions
    from rex.agents.lifecycle import AgentLifecycle
    from rex.agents.run import AgentRunStore
    from rex.agents.runtime import AgentRuntime
    from rex.agents.store import AgentDefinitionStore, definition_revision
    from rex.proactivity.scheduled_monitor import OwnerAgentMonitors
    from rex.proactivity.unattended import CalendarAgentTarget
    from rex.runtime.turn_engine import TurnEngine
    from rex.tools.registry import ToolRegistry
    from tests.test_agent_run import _definition

    authority, raw, inbox = calendar_monitor_setup
    source = raw["calendar"]["accounts"][0]["ics"]
    feed = Path(source["source"])
    feed_text = feed.read_text().replace("20300105T121000Z", "20300105T120000Z")
    if retire == "claim_lookup":
        feed_text = feed_text.replace(
            "END:VCALENDAR",
            "BEGIN:VEVENT\nUID:fixture-event-two\nDTSTART:20300105T120000Z\n"
            "SUMMARY:Another appointment\nEND:VEVENT\nEND:VCALENDAR",
        )
    feed.write_text(feed_text)
    now = datetime(2030, 1, 5, 11, 55, tzinfo=UTC)
    monkeypatch.setattr(authority, "_clock", lambda: now)
    read_ticket = _grant(authority, "monitor")
    paths = tmp_path / "agents"
    definitions = AgentDefinitionStore(users_data_dir=paths)
    definition = definitions.save(
        _definition(
            owner_user_id="alice",
            audit_policy={"custom": True} if retire == "unsupported_policy" else {},
        ),
        actor_user_id="alice",
    )
    target = CalendarAgentTarget(
        definition.agent_id, definition.workspace_scope, definition_revision(definition)
    )
    authority.set_calendar_agent_consent(
        owner_user_id="alice",
        actor_user_id="alice",
        definition_digest=target.definition_digest,
        monitor=read_ticket,
        confirmed_digest=authority.calendar_agent_review_digest(
            target.definition_digest, read_ticket, target=target
        ),
        require_current_review=lambda: None,
        target=target,
    )
    jobs = tmp_path / "jobs.json"
    executed = []
    lookups = []
    recovery_reads = []
    pause_during_workspace_check = Event()
    workspace_renewed = Event()

    def set_workspace(allowed):
        permissions.set_agent_workspace_grant(
            "alice", target.workspace_scope, actor_user_id="alice", allowed=allowed
        )

    if retire == "workspace_renewed_before_admission":
        monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "users.db")
        set_workspace(True)

    def revoke_monitor():
        assert authority.revoke(
            owner_user_id="alice", actor_user_id="alice", grant_id=read_ticket.grant_id
        )

    Runs = _calendar_recovery_store(
        retire, revoke_monitor, pause_during_workspace_check, recovery_reads
    )

    async def run():
        async def pipeline(events, active, _authorize):
            executed.append((events.context.user_id, active.agent_id))
            return "read-only result"

        def open_poll(runs):
            scheduler = Scheduler(jobs, now_func=lambda: now)

            def read_workspaces(_owner):
                if pause_during_workspace_check.is_set():
                    pause_during_workspace_check.clear()
                    definitions.restrict_definition(
                        definition,
                        actor_user_id="alice",
                        confirmed_revision=target.definition_digest,
                        target_status=AgentLifecycle.PAUSED,
                        authorize=lambda: True,
                    )
                return frozenset({target.workspace_scope})

            workspace_options = (
                {}
                if retire == "workspace_renewed_before_admission"
                else {"read_workspaces": read_workspaces}
            )
            runtime = AgentRuntime(
                definitions=definitions,
                runs=runs,
                engine=TurnEngine(),
                registry=ToolRegistry().capability_registry,
                read_permissions=lambda _owner: frozenset(),
                pipeline=pipeline,
                unattended_authority=authority,
                **workspace_options,
            )
            _retire_calendar_authority(
                monkeypatch,
                retire,
                runtime,
                definition,
                revoke_monitor,
                lookups,
                set_workspace,
                workspace_renewed,
            )
            monitors = OwnerAgentMonitors(
                scheduler, runtime, definitions, authority, **workspace_options
            )
            return _install_calendar_poll(scheduler, monitors, retire, source)

        nonlocal now
        with closing(Runs(root=paths)) as runs:
            scheduler = open_poll(runs)
            now += timedelta(minutes=5)
            await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)
            if retire == "workspace_renewed_before_admission":
                assert workspace_renewed.is_set() and executed == []
                with runs._connect("alice") as db:
                    assert db.execute("SELECT 1 FROM agent_monitor_occurrences").fetchall() == []
        if retire in {None, "resume", "workspace_renewed_before_admission"}:
            with closing(AgentRunStore(root=paths)) as restarted:
                scheduler = open_poll(restarted)
                if retire == "resume":
                    scheduler.update_job(CALENDAR_MONITOR_JOB_ID, enabled=False)
                    scheduler.update_job(CALENDAR_MONITOR_JOB_ID, enabled=True)
                now += timedelta(minutes=5)
                await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)
                with restarted._connect("alice") as db:
                    ((key, due_at),) = db.execute(
                        "SELECT trigger_id, due_at FROM agent_monitor_occurrences"
                    ).fetchall()
                assert len(key) == 64 and "fixture-event" not in key
                assert due_at == "2030-01-05T12:00:00+00:00"

    asyncio.run(run())
    assert executed == (
        [("alice", target.agent_id)]
        if retire in {None, "resume", "workspace_renewed_before_admission"}
        else []
    )
    assert len(lookups) == (1 if retire == "claim_lookup" else 0)
    if retire in {"recovery_lock", "definition_during_recovery", "unsupported_policy"}:
        assert not recovery_reads
    assert inbox("alice").get_unread() == []


def _overlap_feed(raw, retire):
    from pathlib import Path

    feed = Path(raw["calendar"]["accounts"][0]["ics"]["source"])
    original = feed.read_text(encoding="utf-8")
    additional_events = (
        "BEGIN:VEVENT\nUID:second-event\nDTSTART:20300105T121500Z\n"
        "DTEND:20300105T124500Z\nSUMMARY:Private second appointment\nEND:VEVENT\n"
    )
    expected = "Your last calendar check found two upcoming events that overlap."
    if retire == "multiple-conflicts":
        additional_events += (
            "BEGIN:VEVENT\nUID:third-event\nDTSTART:20300105T124500Z\n"
            "DTEND:20300105T133000Z\nSUMMARY:Private third appointment\nEND:VEVENT\n"
            "BEGIN:VEVENT\nUID:fourth-event\nDTSTART:20300105T130000Z\n"
            "DTEND:20300105T131000Z\nSUMMARY:Private fourth appointment\nEND:VEVENT\n"
            "BEGIN:VEVENT\nUID:fifth-event\nDTSTART:20300105T131500Z\n"
            "DTEND:20300105T132000Z\nSUMMARY:Private fifth appointment\nEND:VEVENT\n"
        )
        expected = (
            "Your last calendar check found 2 separate groups of overlapping upcoming events."
        )
    feed.write_text(
        original.replace("END:VCALENDAR", additional_events + "END:VCALENDAR"),
        encoding="utf-8",
    )
    return feed, original, expected


def _assert_initial_overlap(scheduler, assistant, expected, engine, inbox, read):
    assert scheduler.run_due_jobs(owner_automation_only=True) == [CALENDAR_MONITOR_JOB_ID]
    assert assistant.review_deferred_contextual_suggestions("alice") == (expected,)
    assert assistant.review_deferred_contextual_suggestions("bob") == ()
    assert engine.take_contextual_text("alice") is None
    assert inbox("alice").get_unread() == []
    read.assert_called_once()


def _change_calendar_registration(retire, raw, scheduler, assistant, policy):
    if retire == "replacement":
        raw["calendar"]["accounts"][0]["ics"]["source"] += ".replacement"
    elif retire == "pause":
        scheduler.update_job(CALENDAR_MONITOR_JOB_ID, enabled=False)
    elif retire == "pause-resume":
        scheduler.update_job(CALENDAR_MONITOR_JOB_ID, enabled=False)
        scheduler.update_job(CALENDAR_MONITOR_JOB_ID, enabled=True)
    elif retire == "replace-job":
        assert scheduler.remove_job(CALENDAR_MONITOR_JOB_ID)
        calendar_monitor.install_resident_calendar_monitor(
            scheduler, is_stopping=lambda: False, record_review=assistant.record_calendar_review
        )
    elif retire == "source":
        policy.set_context_enabled("alice", "integration:calendar", False)
    elif retire == "source-reenabled":
        policy.set_context_enabled("alice", "integration:calendar", False)
        policy.set_context_enabled("alice", "integration:calendar", True)


def _setup_overlap_review(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from rex.assistant import Assistant
    from rex.context.privacy import ContextPrivacyPreferenceStore
    from rex.context.source_policy import ContextSourcePolicyStore, ContextSourceType
    from rex.suggestions.engine import SuggestionEngine

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    policy.register_source(
        "integration:calendar", ContextSourceType.INTEGRATION, owner_user_id="alice"
    )
    preferences = ContextPrivacyPreferenceStore(tmp_path / "preferences")
    preferences.set_proactive_assistance(owner_user_id="alice", enabled=True, actor_user_id="alice")
    preferences.set_contextual_daily_limit(owner_user_id="alice", actor_user_id="alice", limit=1)
    assistant = Assistant.__new__(Assistant)
    assistant._context_privacy_service = SimpleNamespace(preference_store=preferences)
    monkeypatch.setattr(assistant, "_get_or_create_context_source_policy", lambda: policy)
    engine = SuggestionEngine(
        dismissed_path=tmp_path / "dismissed.json",
        automations_path=tmp_path / "automations.json",
        contextual_limit_for_owner=assistant._contextual_daily_limit_for_owner,
    )
    assistant._suggestion_engine = engine
    assert engine._contextual_slot("alice", key="another-suggestion", reserve=True)
    assert not engine.can_offer_contextual_suggestion("alice")
    return assistant, policy, preferences, engine


@pytest.mark.parametrize(
    "retire",
    [
        "replacement",
        "pause",
        "pause-resume",
        "replace-job",
        "source",
        "source-reenabled",
        "opt-out",
        "revoke",
        "resolve",
        "multiple-conflicts",
        "expiry",
        "quiet-hours-during-review",
        "opt-out-during-review",
        "shutdown-during-registration-read",
        "shutdown-during-source-read",
    ],
)
def test_resident_calendar_reuses_one_authorized_read_for_passive_overlap_review(
    calendar_monitor_setup, tmp_path, monkeypatch, retire
):
    import rex.assistant as assistant_module
    from rex.output_routing import runtime as routing_runtime

    authority, raw, inbox = calendar_monitor_setup
    now = datetime(2030, 1, 5, 11, 55, tzinfo=UTC)
    quiet = False
    stopping = False

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(calendar_monitor, "datetime", Clock)
    monkeypatch.setattr(assistant_module, "datetime", Clock)
    monkeypatch.setattr(routing_runtime, "optional_output_in_quiet_hours", lambda _owner: quiet)
    read = Mock(wraps=calendar_monitor.read_scheduled_ics_file)
    monkeypatch.setattr(calendar_monitor, "read_scheduled_ics_file", read)

    feed, original, expected = _overlap_feed(raw, retire)
    monitor = _grant(authority, "monitor")
    assistant, policy, preferences, engine = _setup_overlap_review(tmp_path, monkeypatch)

    scheduler = Scheduler(tmp_path / "scheduler.json", now_func=lambda: now)
    calendar_monitor.install_resident_calendar_monitor(
        scheduler, is_stopping=lambda: stopping, record_review=assistant.record_calendar_review
    )
    now += timedelta(minutes=5)
    _assert_initial_overlap(scheduler, assistant, expected, engine, inbox, read)

    if retire in {
        "replacement",
        "pause",
        "pause-resume",
        "replace-job",
        "source",
        "source-reenabled",
    }:
        _change_calendar_registration(retire, raw, scheduler, assistant, policy)
    elif retire == "opt-out":
        preferences.set_proactive_assistance(
            owner_user_id="alice", enabled=False, actor_user_id="alice"
        )
    elif retire == "revoke":
        authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=monitor.grant_id)
    elif retire in {"shutdown-during-registration-read", "shutdown-during-source-read"}:

        def stop_after_read(read):
            def read_then_stop(*args):
                nonlocal stopping
                result = read(*args)
                stopping = True
                return result

            return read_then_stop

        if retire == "shutdown-during-registration-read":
            monkeypatch.setattr(
                scheduler,
                "resident_registration_is_current",
                stop_after_read(scheduler.resident_registration_is_current),
            )
        else:
            monkeypatch.setattr(
                CalendarAccountResolver,
                "load",
                staticmethod(stop_after_read(CalendarAccountResolver.load)),
            )
        read_consent = Mock(wraps=authority.recheck)
        monkeypatch.setattr(authority, "recheck", read_consent)
    elif retire.endswith("-during-review"):
        read_policy = policy.context_eligible_policy

        def change_policy_during_read(*args, **kwargs):
            nonlocal quiet
            eligible = read_policy(*args, **kwargs)
            if retire == "quiet-hours-during-review":
                quiet = True
            else:
                preferences.set_proactive_assistance(
                    owner_user_id="alice", enabled=False, actor_user_id="alice"
                )
            return eligible

        monkeypatch.setattr(policy, "context_eligible_policy", change_policy_during_read)
    else:
        now += timedelta(minutes=5)
        if retire == "resolve":
            feed.write_text(original, encoding="utf-8")
            assert scheduler.run_due_jobs(owner_automation_only=True) == [CALENDAR_MONITOR_JOB_ID]
    assert assistant.review_deferred_contextual_suggestions("alice") == ()
    if retire.startswith("shutdown-during-"):
        assert stopping
        read_consent.assert_not_called()
    restored = {"source-reenabled", "pause-resume", "replace-job"}
    if retire in restored:
        now += timedelta(minutes=5)
        _assert_overlap_restored(scheduler, assistant, expected)
    assert read.call_count == (2 if retire in restored | {"resolve"} else 1)


def _assert_overlap_restored(scheduler, assistant, expected):
    assert scheduler.run_due_jobs(owner_automation_only=True) == [CALENDAR_MONITOR_JOB_ID]
    assert assistant.review_deferred_contextual_suggestions("alice") == (expected,)


@pytest.mark.parametrize(
    ("retirement", "expected"),
    [
        ("before-preferences", []),
        ("preferences", ["preferences"]),
        ("quiet-hours", ["preferences", "quiet-hours"]),
        ("source-policy", ["preferences", "quiet-hours", "source-policy"]),
    ],
)
def test_calendar_review_stops_private_reads_when_observation_retires(
    monkeypatch, retirement, expected
):
    from types import SimpleNamespace

    from rex.assistant import Assistant
    from rex.output_routing import runtime as routing_runtime

    current = retirement != "before-preferences"
    reads = []

    def read(stage, result):
        nonlocal current
        reads.append(stage)
        if retirement == stage:
            current = False
        return result

    assistant = Assistant.__new__(Assistant)
    assistant._context_privacy_service = SimpleNamespace(
        preference_store=SimpleNamespace(
            get=lambda _owner: read("preferences", SimpleNamespace(proactive_assistance=True))
        )
    )
    monkeypatch.setattr(
        routing_runtime, "optional_output_in_quiet_hours", lambda _owner: read("quiet-hours", False)
    )
    monkeypatch.setattr(
        assistant,
        "_get_or_create_context_source_policy",
        lambda: SimpleNamespace(
            context_eligible_policy=lambda *_args, **_kwargs: read("source-policy", True)
        ),
    )
    evaluator = Mock()
    monkeypatch.setattr(assistant, "_get_or_create_proactive_evaluator", lambda: evaluator)
    engine = Mock()
    assistant._suggestion_engine = engine

    assistant.record_calendar_review("alice", [], datetime.now(UTC), lambda: current)

    assert reads == expected
    evaluator.calendar_overlap.assert_not_called()
    assert engine.update_calendar_review.call_args.args == ("alice", None)


def test_resident_calendar_cannot_run_a_replaced_callback(tmp_path, monkeypatch):
    now = datetime(2030, 1, 5, 12, tzinfo=UTC)
    path = tmp_path / "scheduler.json"
    scheduler = Scheduler(path, now_func=lambda: now)
    calendar_monitor.install_resident_calendar_monitor(scheduler, is_stopping=lambda: False)
    unrelated = Mock()
    scheduler.register_callback("unrelated", unrelated)
    now += timedelta(minutes=5)
    claim = scheduler._run_job

    def replace_before_claim(job_id, **kwargs):
        Scheduler(path).update_job(job_id, callback_name="unrelated")
        return claim(job_id, **kwargs)

    monkeypatch.setattr(scheduler, "_run_job", replace_before_claim)
    assert scheduler.run_due_jobs(owner_automation_only=True) == []
    unrelated.assert_not_called()


def test_resident_calendar_stop_during_read_withholds_notice(calendar_monitor_setup, monkeypatch):
    authority, _, inbox = calendar_monitor_setup
    _grant(authority, "monitor")
    _grant(authority, "notify", channel="mobile")
    stopped = False
    read = calendar_monitor.read_scheduled_ics_file

    def read_then_stop(source, *, may_read):
        nonlocal stopped
        events = read(source, may_read=may_read)
        assert events
        stopped = True
        return events

    monkeypatch.setattr(calendar_monitor, "read_scheduled_ics_file", read_then_stop)
    calendar_monitor.run_calendar_monitor(is_stopping=lambda: stopped)
    assert inbox("alice").get_unread() == []


def test_resident_calendar_pause_during_read_withholds_notice(
    calendar_monitor_setup, tmp_path, monkeypatch
):
    authority, _, inbox = calendar_monitor_setup
    _grant(authority, "monitor")
    _grant(authority, "notify", channel="mobile")
    now = datetime(2030, 1, 5, 12, tzinfo=UTC)
    path = tmp_path / "scheduler.json"
    scheduler = Scheduler(path, now_func=lambda: now)
    calendar_monitor.install_resident_calendar_monitor(scheduler, is_stopping=lambda: False)
    now += timedelta(minutes=5)
    read = calendar_monitor.read_scheduled_ics_file

    def read_then_pause(source, *, may_read):
        events = read(source, may_read=may_read)
        assert events
        Scheduler(path).update_job(CALENDAR_MONITOR_JOB_ID, enabled=False)
        return events

    monkeypatch.setattr(calendar_monitor, "read_scheduled_ics_file", read_then_pause)
    assert scheduler.run_due_jobs(owner_automation_only=True) == []
    assert not scheduler.get_job(CALENDAR_MONITOR_JOB_ID).enabled
    assert inbox("alice").get_unread() == []
