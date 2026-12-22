"""Check exact, owner-scoped Home Assistant light consent without network access."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
import requests

from rex.ha.configured import HAConnection
from rex.permissions import Permission
from rex.proactivity import home_light_monitor
from rex.proactivity.unattended import (
    AgentConsentTarget,
    HomeLightAgentTarget,
    UnattendedAuthority,
    UnattendedGrantStore,
    UnattendedKind,
)
from tests.test_agent_run import OTHER, OWNER


@pytest.fixture
def consent(tmp_path):
    clock = Mock(return_value=datetime(2030, 1, 5, 12, tzinfo=UTC))
    store = UnattendedGrantStore(tmp_path)
    authority = UnattendedAuthority(store, clock=clock)
    connection = HAConnection("https://home.example", "synthetic", 2, True)
    target = HomeLightAgentTarget(
        AgentConsentTarget("resident-agent", "synthetic-workspace", "a" * 64),
        "light.desk",
        connection.digest(),
    )
    request = {"owner_user_id": OWNER, "actor_user_id": OWNER, "target": target}
    digest = authority.review_home_light_agent_consent(**request)
    return authority, store, clock, connection, request, digest


def test_review_is_owner_exact_single_use_and_durable(consent):
    authority, store, clock, connection, request, digest = consent
    target = request["target"]
    assert authority.home_light_agent_approval(OWNER) is None
    with pytest.raises(PermissionError):
        authority.review_home_light_agent_consent(**(request | {"actor_user_id": OTHER}))
    for other in (
        replace(target, entity_id="light.other"),
        replace(target, connection_digest=replace(connection, token="rotated").digest()),
        replace(target, agent=replace(target.agent, definition_digest="b" * 64)),
        replace(target, agent=replace(target.agent, workspace_scope="other-workspace")),
    ):
        with pytest.raises(PermissionError):
            authority.set_home_light_agent_consent(
                **(request | {"target": other}),
                confirmed_digest=digest,
                require_current_review=lambda: None,
            )

    check = Mock(side_effect=[None, PermissionError("visit retired")])
    with pytest.raises(PermissionError):
        authority.set_home_light_agent_consent(
            **request, confirmed_digest=digest, require_current_review=check
        )
    assert authority.home_light_agent_approval(OWNER) is None
    saved = authority.set_home_light_agent_consent(
        **request, confirmed_digest=digest, require_current_review=lambda: None
    )
    with pytest.raises(PermissionError):
        authority.set_home_light_agent_consent(
            **request, confirmed_digest=digest, require_current_review=lambda: None
        )
    restored = UnattendedAuthority(store, clock=clock)
    approval = restored.home_light_agent_approval(OWNER)
    assert approval == saved
    assert restored.home_light_agent_approval(OTHER) is None
    assert not restored.check(OWNER, UnattendedKind.MONITOR, saved.grant.source).allowed
    assert not restored.check(OWNER, UnattendedKind.ACT, "home_assistant").allowed

    authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=True)
    assert restored.home_light_agent_approval(OWNER) is None
    authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=False)
    assert restored.home_light_agent_approval(OWNER) != approval
    clock.return_value += timedelta(hours=24)
    assert restored.home_light_agent_approval(OWNER) is None


@pytest.mark.parametrize(
    "entity_id", ["switch.desk", "light.desk/../garage", "light.*", "Light.Desk"]
)
def test_observation_target_is_one_exact_light(consent, entity_id):
    with pytest.raises(ValueError):
        replace(consent[4]["target"], entity_id=entity_id)


def _retire_on_approval_recheck(
    monkeypatch,
    scenario,
    consent,
    current_connection,
    dispatch_reads,
    permissions,
    registration_current,
):
    authority, _, _, connection, _, _ = consent
    read_approval = authority.home_light_agent_approval
    checks_since_connection_read = 0

    def read_and_retire(owner):
        nonlocal checks_since_connection_read
        result = read_approval(owner)
        before_dispatch = not dispatch_reads() and current_connection.called
        before_return = dispatch_reads() > 0 and current_connection.call_count > dispatch_reads()
        if (scenario.endswith("-before-dispatch") and before_dispatch) or (
            scenario.endswith("-before-return") and before_return
        ):
            checks_since_connection_read += 1
            if checks_since_connection_read == 2:
                if scenario.startswith("permission"):
                    permissions.return_value = []
                elif scenario.startswith("registration"):
                    registration_current.return_value = False
                else:
                    current_connection.return_value = replace(connection, token="rotated")
        return result

    monkeypatch.setattr(authority, "home_light_agent_approval", read_and_retire)


def _read_light_state(scenario, consent, permissions, current_connection, elapsed, before):
    authority, _, clock, connection, _, _ = consent
    if scenario == "timeout":
        raise requests.Timeout()
    if scenario == "late-sample":
        elapsed.return_value = connection.timeout + 0.01
    if scenario == "permission-withdrawn-during-read":
        permissions.return_value = []
    if scenario == "connection-replaced-during-read":
        current_connection.return_value = replace(connection, token="rotated")
    if scenario == "expired-during-read":
        clock.return_value += timedelta(hours=24)
    if scenario == "revoked-during-read":
        authority.clear_home_light_agent_consent(
            owner_user_id=OWNER, actor_user_id=OWNER, require_current_review=lambda: None
        )
    return Mock(
        status_code=200,
        **{
            "json.return_value": {
                "entity_id": "light.other" if scenario == "other-entity" else "light.desk",
                "state": "unavailable" if scenario == "unknown" else "on",
                "last_changed": {
                    "missing-change-time": None,
                    "future-change-time": (before + timedelta(days=1)).isoformat(),
                    "naive-change-time": before.replace(tzinfo=None).isoformat(),
                }.get(scenario, before.isoformat()),
            }
        },
    )


@pytest.mark.parametrize(
    ("scenario", "observed", "reads"),
    [
        ("current", "on", 1),
        ("unknown", None, 1),
        ("other-entity", None, 1),
        ("missing-change-time", None, 1),
        ("future-change-time", None, 1),
        ("naive-change-time", None, 1),
        ("permission-retired", None, 0),
        ("permission-withdrawn-before-dispatch", None, 0),
        ("permission-withdrawn-during-read", None, 1),
        ("permission-withdrawn-before-return", None, 1),
        ("registration-retired-before-dispatch", None, 0),
        ("registration-retired-before-return", None, 1),
        ("agent-paused", None, 0),
        ("connection-replaced", None, 0),
        ("connection-replaced-before-dispatch", None, 0),
        ("connection-replaced-during-worker-start", None, 0),
        ("connection-replaced-during-read", None, 1),
        ("connection-replaced-before-return", None, 1),
        ("revoked-during-read", None, 1),
        ("expired-during-read", None, 1),
        ("late-sample", None, 1),
        ("timeout", None, 1),
    ],
)
def test_observation_rechecks_live_authority(consent, monkeypatch, scenario, observed, reads):
    authority, _, _, connection, request, digest = consent
    current_connection = Mock(return_value=connection)
    permissions = Mock(return_value=[Permission.ha_control])
    registration_current = Mock(return_value=True)
    monkeypatch.setattr(HAConnection, "read_current", current_connection)
    monkeypatch.setattr(home_light_monitor, "get_permissions", permissions)
    if scenario == "permission-retired":
        permissions.return_value = []
    if scenario == "connection-replaced":
        current_connection.return_value = replace(connection, base_url="https://other.example")
    authority.set_home_light_agent_consent(
        **request, confirmed_digest=digest, require_current_review=lambda: None
    )
    approval = authority.home_light_agent_approval(OWNER)
    assert approval is not None
    before = datetime.now(UTC) - timedelta(minutes=1)
    elapsed = Mock(return_value=0.0)
    monkeypatch.setattr(home_light_monitor, "monotonic", elapsed)
    connection_reads_at_dispatch = 0

    if scenario.endswith(("-before-dispatch", "-before-return")):
        _retire_on_approval_recheck(
            monkeypatch,
            scenario,
            consent,
            current_connection,
            lambda: connection_reads_at_dispatch,
            permissions,
            registration_current,
        )

    def get(url, **options):
        nonlocal connection_reads_at_dispatch
        connection_reads_at_dispatch = current_connection.call_count
        assert url == "https://home.example/api/states/light.desk"
        assert options["allow_redirects"] is False
        return _read_light_state(
            scenario, consent, permissions, current_connection, elapsed, before
        )

    reader = Mock(side_effect=get)
    monkeypatch.setattr(requests, "get", reader)

    def read_in_process(connection, entity_id, *, may_dispatch, **_):
        if scenario == "connection-replaced-during-worker-start":
            current_connection.return_value = replace(connection, token="rotated")
        if may_dispatch():
            return connection.client().get_state(entity_id)
        return None

    monkeypatch.setattr(home_light_monitor, "read_home_light_state", read_in_process)
    options = {
        "approval": approval,
        "authority": authority,
        "agent_is_current": lambda: scenario != "agent-paused",
        "registration_is_current": registration_current,
    }
    assert home_light_monitor.read_approved_home_light(OTHER, **options) is None
    assert not current_connection.called
    observation = home_light_monitor.read_approved_home_light(OWNER, **options)
    assert (observation.state if observation else None) == observed
    if observation is not None:
        assert observation.changed_at == before <= observation.sampled_at
    assert reader.call_count == reads
    if scenario in {"permission-retired", "agent-paused"}:
        assert not current_connection.called
