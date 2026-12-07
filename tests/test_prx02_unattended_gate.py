"""PRX-02: unattended proactive work needs explicit owner-scoped grants.

Synthetic users and grant stores under ``tmp_path`` only.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest

from rex.proactivity import unattended
from rex.proactivity.unattended import (
    AgentConsentTarget,
    GateDecision,
    QuietHours,
    UnattendedAuthority,
    UnattendedGrantStore,
    UnattendedKind,
)

NOW = datetime(2026, 11, 21, 15, 0, tzinfo=UTC)  # 09:00 in America/Chicago


class _Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class _LocationGrants:
    def __init__(self, enabled: set[str]) -> None:
        self.enabled = enabled

    def is_assist_enabled(self, owner: str) -> bool:
        return owner in self.enabled


@pytest.fixture()
def clock():
    return _Clock()


@pytest.fixture()
def store(tmp_path):
    return UnattendedGrantStore(tmp_path / "users")


def _authority(store, clock, location=None) -> UnattendedAuthority:
    return UnattendedAuthority(store, location_grants=location, clock=clock)


def _grant(authority, owner="alice", kind=UnattendedKind.MONITOR, source="calendar", **kw):
    return authority.grant(
        owner_user_id=owner,
        actor_user_id=owner,
        kind=kind,
        source=source,
        lifetime=kw.pop("lifetime", timedelta(days=7)),
        **kw,
    )


def _grant_light(authority, digest, *, actor="alice", first_run=NOW + timedelta(hours=2)):
    return authority.grant_scheduled_light(
        owner_user_id="alice",
        actor_user_id=actor,
        binding_digest=digest,
        first_run=first_run,
        require_current_consent=lambda: None,
    )


def test_absent_preferences_deny_everything(store, clock) -> None:
    authority = _authority(store, clock)
    for kind, kwargs in (
        (UnattendedKind.MONITOR, {}),
        (UnattendedKind.NOTIFY, {"channel": "mobile"}),
        (UnattendedKind.ACT, {"action_class": "home_assistant.light"}),
    ):
        result = authority.check("alice", kind, "calendar", **kwargs)
        assert result.decision is GateDecision.DENY
        assert result.reason == "no_active_grant"


def test_grants_are_owner_scoped_between_two_users(store, clock) -> None:
    authority = _authority(store, clock)
    _grant(authority, owner="alice")
    assert authority.check("alice", "monitor", "calendar").allowed
    assert not authority.check("bob", "monitor", "calendar").allowed


@pytest.mark.parametrize("actor", ["bob", "admin", "household"])
def test_only_the_owner_can_grant_revoke_or_pause(store, clock, actor) -> None:
    authority = _authority(store, clock)
    with pytest.raises(PermissionError):
        authority.grant(
            owner_user_id="alice",
            actor_user_id=actor,
            kind="monitor",
            source="calendar",
            lifetime=timedelta(days=1),
        )
    grant = _grant(authority)
    with pytest.raises(PermissionError):
        authority.revoke(owner_user_id="alice", actor_user_id=actor, grant_id=grant.grant_id)
    with pytest.raises(PermissionError):
        authority.set_paused(owner_user_id="alice", actor_user_id=actor, paused=True)


def test_grant_kinds_do_not_imply_each_other(store, clock) -> None:
    authority = _authority(store, clock)
    _grant(authority, source="calendar")
    assert not authority.check("alice", "notify", "calendar", channel="mobile").allowed
    assert not authority.check("alice", "act", "calendar", action_class="x.y").allowed
    assert not authority.check("alice", "monitor", "weather").allowed
    _grant(authority, kind="act", source="home_assistant", action_class="home_assistant.light")
    assert not authority.check(
        "alice", "act", "home_assistant", action_class="home_assistant.lock"
    ).allowed


def test_scheduled_monitor_consent_is_owner_scoped_and_expires_without_renewal(
    store, clock
) -> None:
    authority = _authority(store, clock)
    with pytest.raises(PermissionError):
        authority.set_scheduled_monitoring(owner_user_id="alice", actor_user_id="bob", allowed=True)
    assert authority.scheduled_monitoring_status("alice", actor_user_id="alice").expires_at is None
    saved = authority.set_scheduled_monitoring(
        owner_user_id="alice", actor_user_id="alice", allowed=True
    )
    assert saved.expires_at == NOW + timedelta(hours=24)
    assert authority.check("alice", "monitor", "schedule").allowed
    assert not authority.check("bob", "monitor", "schedule").allowed
    assert not authority.check("alice", "notify", "schedule", channel="desktop").allowed
    assert not authority.check(
        "alice", "act", "schedule", action_class="home_assistant.light"
    ).allowed
    clock.now = NOW + timedelta(hours=1)
    retry = authority.set_scheduled_monitoring(
        owner_user_id="alice", actor_user_id="alice", allowed=True
    )
    assert retry.expires_at == saved.expires_at
    assert len(authority.list_grants("alice", actor_user_id="alice")) == 1
    clock.now = NOW + timedelta(hours=24)
    assert authority.scheduled_monitoring_status("alice", actor_user_id="alice").expires_at is None
    assert not authority.check("alice", "monitor", "schedule").allowed


def test_inbox_agent_consent_is_exact_single_use_and_owner_scoped(store, clock):
    authority = _authority(store, clock)
    mailbox = "a" * 64
    target = AgentConsentTarget("inbox-check", "private-alice", "b" * 64)
    request = {
        "owner_user_id": "alice",
        "actor_user_id": "alice",
        "target": target,
        "mailbox_key": mailbox,
    }
    with pytest.raises(PermissionError):
        authority.review_inbox_agent_consent(**(request | {"actor_user_id": "bob"}))
    digest = authority.review_inbox_agent_consent(**request)
    save = {**request, "confirmed_digest": digest, "require_current_review": lambda: None}
    for replacement in (
        {"target": replace(target, agent_id="different-agent")},
        {"target": replace(target, workspace_scope="different-workspace")},
        {"target": replace(target, definition_digest="c" * 64)},
        {"mailbox_key": "d" * 64},
        {"owner_user_id": "bob", "actor_user_id": "bob"},
    ):
        with pytest.raises(PermissionError):
            authority.set_inbox_agent_consent(**(save | replacement))
    grant = authority.set_inbox_agent_consent(**save)
    with pytest.raises(PermissionError):
        authority.set_inbox_agent_consent(**save)
    fresh_authority = _authority(store, clock)
    assert fresh_authority.admit_inbox_agent("alice", mailbox) == grant
    assert fresh_authority.admit_inbox_agent("alice", "d" * 64) is None
    assert fresh_authority.admit_inbox_agent("bob", mailbox) is None
    assert grant.created_at == NOW
    assert grant.expires_at == NOW + timedelta(hours=24)
    assert grant.to_json()["binding_digest"] != mailbox
    with pytest.raises(ValueError):
        _grant(authority, source=grant.source)
    assert not authority.check("alice", "monitor", grant.source).allowed
    assert not authority.check("alice", "notify", grant.source, channel="mobile").allowed
    authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=True)
    assert fresh_authority.admit_inbox_agent("alice", mailbox) is None
    authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=False)
    assert fresh_authority.admit_inbox_agent("alice", mailbox) == grant
    clock.now = grant.expires_at
    assert fresh_authority.admit_inbox_agent("alice", mailbox) is None


def test_inbox_agent_replacement_and_clear_check_at_the_write_boundary(store, clock, monkeypatch):
    authority = _authority(store, clock)
    calendar = _grant(authority, source="calendar")
    target = AgentConsentTarget("inbox-check", "private-alice", "b" * 64)
    mailbox = "a" * 64
    owner = {"owner_user_id": "alice", "actor_user_id": "alice"}
    reviewed = {**owner, "target": target, "mailbox_key": mailbox}
    visit_open = True

    def require_review():
        if not visit_open:
            raise PermissionError("review ended")

    def save():
        return authority.set_inbox_agent_consent(
            **reviewed,
            confirmed_digest=authority.review_inbox_agent_consent(**reviewed),
            require_current_review=require_review,
        )

    original = save()
    replacement = save()
    assert replacement.grant_id != original.grant_id
    before = store.load("alice")
    assert before.grants == (calendar, replace(original, revoked_at=NOW), replacement)
    original_write = unattended.atomic_write_text

    def retire_at_replace(path, data, *, before_replace):
        def retire():
            nonlocal visit_open
            visit_open = False
            before_replace()

        original_write(path, data, before_replace=retire)

    with monkeypatch.context() as patch:
        patch.setattr(unattended, "atomic_write_text", retire_at_replace)
        with pytest.raises(PermissionError, match="review ended"):
            save()
        assert store.load("alice") == before
        visit_open = True
        with pytest.raises(PermissionError, match="review ended"):
            authority.clear_inbox_agent_consent(**owner, require_current_review=require_review)
        assert store.load("alice") == before
    visit_open = True
    authority.clear_inbox_agent_consent(**owner, require_current_review=require_review)
    assert authority.admit_inbox_agent("alice", mailbox) is None
    assert authority.check("alice", "monitor", "calendar").grant_id == calendar.grant_id


@pytest.mark.parametrize("allowed", [True, False])
def test_scheduled_monitor_consent_checks_visit_after_preparing_replacement(
    store, clock, monkeypatch, allowed
) -> None:
    authority = _authority(store, clock)
    authority.set_scheduled_monitoring(
        owner_user_id="alice", actor_user_id="alice", allowed=not allowed
    )
    before = store.load("alice")
    visit_open = True
    original_write = unattended.atomic_write_text

    def require_visit() -> None:
        if not visit_open:
            raise PermissionError("Settings visit ended")

    def stage_and_retire(path, data, *, before_replace):
        def retire_before_replace():
            nonlocal visit_open
            visit_open = False
            before_replace()

        original_write(path, data, before_replace=retire_before_replace)

    monkeypatch.setattr(unattended, "atomic_write_text", stage_and_retire)
    with pytest.raises(PermissionError, match="Settings visit ended"):
        authority.set_scheduled_monitoring(
            owner_user_id="alice",
            actor_user_id="alice",
            allowed=allowed,
            require_current_visit=require_visit,
        )
    assert not visit_open
    assert store.load("alice") == before


def test_revoking_scheduled_monitoring_checks_the_current_source_and_preserves_other_grants(
    store, clock
) -> None:
    authority = _authority(store, clock)
    _grant(authority, source="schedule")
    _grant(authority, source="schedule")
    _grant(authority, source="calendar")
    _grant(authority, owner="bob", source="schedule")
    _, ticket = authority.admit("alice", "monitor", "schedule")
    assert ticket is not None
    saved = authority.set_scheduled_monitoring(
        owner_user_id="alice", actor_user_id="alice", allowed=False
    )
    assert saved.expires_at is None
    assert not authority.recheck(ticket).allowed
    assert authority.check("alice", "monitor", "calendar").allowed
    assert authority.check("bob", "monitor", "schedule").allowed
    authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=True)
    with pytest.raises(PermissionError, match="paused"):
        authority.set_scheduled_monitoring(
            owner_user_id="alice", actor_user_id="alice", allowed=True
        )
    assert authority.scheduled_monitoring_status("alice", actor_user_id="alice").paused


def test_expired_and_revoked_grants_deny(store, clock) -> None:
    authority = _authority(store, clock)
    short = _grant(authority, lifetime=timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    assert authority.check("alice", "monitor", "calendar").reason == "no_active_grant"
    clock.now = NOW
    assert authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=short.grant_id)
    assert not authority.check("alice", "monitor", "calendar").allowed


def test_grants_survive_restart_and_revocation_persists(store, clock, tmp_path) -> None:
    grant = _grant(_authority(store, clock))
    restarted = _authority(UnattendedGrantStore(tmp_path / "users"), clock)
    assert restarted.check("alice", "monitor", "calendar").allowed
    restarted.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id)
    again = _authority(UnattendedGrantStore(tmp_path / "users"), clock)
    assert not again.check("alice", "monitor", "calendar").allowed


def test_queued_action_loses_permission_when_revoked(store, clock) -> None:
    authority = _authority(store, clock)
    grant = _grant(
        authority, kind="act", source="home_assistant", action_class="home_assistant.light"
    )
    result, ticket = authority.admit(
        "alice", "act", "home_assistant", action_class="home_assistant.light"
    )
    assert result.allowed and ticket is not None
    authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id)
    recheck = authority.recheck(ticket)
    assert recheck.decision is GateDecision.DENY


def test_queued_work_stops_when_paused_and_after_any_authority_change(store, clock) -> None:
    authority = _authority(store, clock)
    _grant(authority)
    _result, ticket = authority.admit("alice", "monitor", "calendar")
    assert ticket is not None and authority.recheck(ticket).allowed
    authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=True)
    assert authority.recheck(ticket).reason == "paused"
    authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=False)
    # Resuming does not silently revive work admitted under the old revision.
    assert authority.recheck(ticket).reason == "authority_changed"


def test_expiry_during_pending_work_denies_at_the_boundary(store, clock) -> None:
    authority = _authority(store, clock)
    _grant(authority, lifetime=timedelta(minutes=10))
    _result, ticket = authority.admit("alice", "monitor", "calendar")
    clock.now = NOW + timedelta(minutes=11)
    assert authority.recheck(ticket).decision is GateDecision.DENY


def test_quiet_hours_defer_notifications_but_not_urgent_ones(store, clock) -> None:
    authority = _authority(store, clock)
    _grant(authority, kind="notify", source="host_health", channel="desktop")
    authority.set_quiet_hours(
        owner_user_id="alice",
        actor_user_id="alice",
        quiet_hours=QuietHours(time(22, 0), time(7, 0), "America/Chicago"),
    )
    assert authority.check("alice", "notify", "host_health", channel="desktop").allowed
    clock.now = datetime(2026, 11, 22, 5, 0, tzinfo=UTC)  # 23:00 Chicago
    deferred = authority.check("alice", "notify", "host_health", channel="desktop")
    assert deferred.decision is GateDecision.DEFER
    urgent = authority.check("alice", "notify", "host_health", channel="desktop", urgent=True)
    assert urgent.allowed


def test_notifications_never_go_to_another_persons_channel(store, clock) -> None:
    authority = _authority(store, clock)
    with pytest.raises(ValueError):
        _grant(authority, kind="notify", source="calendar", channel="sms:+15550100")
    result = authority.check("alice", "notify", "calendar", channel="bob")
    assert result.reason == "channel_not_owner_private"


def test_location_monitoring_needs_live_location_assist(store, clock) -> None:
    location = _LocationGrants({"alice"})
    authority = _authority(store, clock, location)
    _grant(authority, source="location")
    assert authority.check("alice", "monitor", "location").allowed
    location.enabled.clear()
    assert authority.check("alice", "monitor", "location").reason == "location_assist_not_granted"
    no_location_service = _authority(store, clock)
    assert not no_location_service.check("alice", "monitor", "location").allowed


def test_corrupt_or_foreign_store_fails_closed(store, clock, tmp_path) -> None:
    authority = _authority(store, clock)
    _grant(authority)
    path = tmp_path / "users" / "alice" / "unattended_grants.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["owner_user_id"] = "bob"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert authority.check("alice", "monitor", "calendar").reason == "grants_unreadable"
    path.write_text("not json", encoding="utf-8")
    assert authority.check("alice", "monitor", "calendar").reason == "grants_unreadable"
    with pytest.raises(ValueError):
        _grant(authority)  # never overwrites unreadable state


@pytest.mark.parametrize("owner", ["", "../alice", None])
def test_invalid_identity_denies(store, clock, owner) -> None:
    assert _authority(store, clock).check(owner, "monitor", "calendar").decision is (
        GateDecision.DENY
    )


def test_lifetime_bounds_and_invalid_tokens(store, clock) -> None:
    authority = _authority(store, clock)
    with pytest.raises(ValueError):
        _grant(authority, lifetime=timedelta(days=400))
    with pytest.raises(ValueError):
        _grant(authority, lifetime=timedelta(0))
    with pytest.raises(ValueError):
        _grant(authority, source="Calendar Events!")


def test_audit_records_are_content_free(store, clock) -> None:
    authority = _authority(store, clock)
    grant = _grant(authority)
    record = authority.check("alice", "monitor", "calendar").audit_record()
    assert set(record) == {"decision", "reason", "kind", "source", "grant_id", "revision"}
    assert record["grant_id"] == grant.grant_id
    assert "alice" not in json.dumps(record)


def test_scheduled_light_grant_is_exact_and_survives_restart(store, clock, tmp_path) -> None:
    authority = _authority(store, clock)
    digest = "a" * 64
    grant = _grant_light(authority, digest)
    restarted = _authority(UnattendedGrantStore(tmp_path / "users"), clock)
    _, ticket = restarted.admit_scheduled_light("alice", grant.grant_id, digest)
    assert ticket is not None and restarted.recheck(ticket).allowed
    assert not restarted.recheck(replace(ticket, kind=UnattendedKind.MONITOR)).allowed
    assert digest not in json.dumps(restarted.recheck(ticket).audit_record())
    for owner, grant_id, binding in (
        ("bob", grant.grant_id, digest),
        ("alice", "ugrant-" + "0" * 24, digest),
        ("alice", grant.grant_id, "b" * 64),
    ):
        result, denied_ticket = restarted.admit_scheduled_light(owner, grant_id, binding)
        assert not result.allowed and denied_ticket is None
    assert not restarted.check(
        "alice", "act", "scheduled_workflow", action_class="home_assistant.light"
    ).allowed


def test_scheduled_light_requires_separate_consent_and_does_not_replace_a_grant(store, clock):
    authority = _authority(store, clock)
    digest = "a" * 64
    broad = _grant(
        authority, kind="act", source="home_assistant", action_class="home_assistant.light"
    )
    assert authority.admit_scheduled_light("alice", broad.grant_id, digest)[1] is None
    with pytest.raises(ValueError):
        _grant(
            authority, kind="act", source="scheduled_workflow", action_class="home_assistant.light"
        )
    with pytest.raises(PermissionError):
        _grant_light(authority, digest, actor="bob")
    first = _grant_light(authority, digest)
    _, ticket = authority.admit_scheduled_light("alice", first.grant_id, digest)
    assert ticket is not None
    authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=first.grant_id)
    newer = _grant_light(authority, digest)
    assert newer.grant_id != first.grant_id
    assert not authority.recheck(ticket).allowed
    _, replacement = authority.admit_scheduled_light("alice", newer.grant_id, digest)
    assert replacement is not None
    clock.now += timedelta(hours=24)
    assert not authority.recheck(replacement).allowed


def test_scheduled_light_rejects_invalid_binding_and_stripped_persisted_binding(
    store, clock, tmp_path
):
    authority = _authority(store, clock)
    with pytest.raises(ValueError):
        _grant_light(authority, "")
    digest = "a" * 64
    grant = _grant_light(authority, digest)
    path = tmp_path / "users" / "alice" / "unattended_grants.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 2
    for removed in (True, False):
        modified = {**payload, "grants": [dict(payload["grants"][0])]}
        if removed:
            modified["grants"][0].pop("binding_digest")
        else:
            modified["version"] = 1
        path.write_text(json.dumps(modified), encoding="utf-8")
        assert authority.admit_scheduled_light("alice", grant.grant_id, digest)[1] is None


def test_scheduled_light_respects_quiet_hours_and_pause(store, clock) -> None:
    authority = _authority(store, clock)
    digest = "a" * 64
    grant = _grant_light(authority, digest)
    _, ticket = authority.admit_scheduled_light("alice", grant.grant_id, digest)
    assert ticket is not None
    authority.set_quiet_hours(
        owner_user_id="alice",
        actor_user_id="alice",
        quiet_hours=QuietHours(time(14), time(16), "UTC"),
    )
    decision, deferred = authority.admit_scheduled_light("alice", grant.grant_id, digest)
    assert decision.decision is GateDecision.DEFER and deferred is None
    assert not authority.recheck(ticket, urgent=True).allowed
    authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=True)
    with pytest.raises(PermissionError, match="paused"):
        _grant_light(authority, digest)


@pytest.mark.parametrize("first_run", [NOW, NOW - timedelta(hours=1), NOW + timedelta(hours=24)])
def test_scheduled_light_first_run_must_fit_grant_window(store, clock, first_run):
    authority = _authority(store, clock)
    with pytest.raises(ValueError, match="before consent expires"):
        _grant_light(authority, "a" * 64, first_run=first_run)
    assert authority.list_grants("alice", actor_user_id="alice") == []


def test_grants_refuse_redirected_owner_path_even_after_read(tmp_path, clock, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    authority = UnattendedAuthority(clock=clock)
    _grant(authority)
    owner_path = tmp_path / "alice"
    grants_path = owner_path / "proactivity" / "unattended_grants.json"
    redirected = False
    original_read = Path.read_text
    original_redirect = unattended.is_redirected_path

    def read(path, *args, **kwargs):
        nonlocal redirected
        value = original_read(path, *args, **kwargs)
        if path == grants_path:
            redirected = True
        return value

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(
        unattended,
        "is_redirected_path",
        lambda path: (path == owner_path and redirected) or original_redirect(path),
    )
    assert authority.check("alice", "monitor", "calendar").reason == "grants_unreadable"
    with pytest.raises(ValueError, match="invalid unattended grant path"):
        _grant_light(authority, "a" * 64)
