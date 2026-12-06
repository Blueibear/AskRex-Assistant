"""MEM-01: memory context is ranked and bounded (8 records, 1,500 tokens).

Synthetic records only.  The scale test is a deterministic local check of the
bounds and selection quality, not a live model or hardware latency claim.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from rex.actions.lifecycle import lifecycle_from_legacy_status
from rex.config import ContextBudgetConfig
from rex.context.budget import ModelContextBudget, conservative_token_count
from rex.context.builder import ContextBuilder
from rex.context.revisions import ContextCacheRequest
from rex.context.source_policy import (
    PROCEDURAL_MEMORY_SOURCE_ID,
    STRUCTURED_MEMORY_SOURCE_ID,
    ContextSourcePolicyStore,
    ContextSourceType,
)
from rex.memory import LongTermMemory
from rex.memory_retrieval import (
    DEFAULT_MAX_RECORDS,
    DEFAULT_MAX_TOKENS,
    MemoryCandidate,
    estimate_tokens,
    memory_budget,
    select_memories,
)
from rex.procedural_memory import (
    ProceduralMemory,
    ProcedureDefinition,
    ProcedureScope,
    ProcedureStoreError,
)
from rex.runtime.turn import AuthorizationSnapshotRef, TurnScope
from rex.tools.execution import ToolOperation
from tests.procedure_fixtures import seed_verified_procedure

NOW = datetime(2026, 11, 21, tzinfo=UTC)


def _record(index: int, text: str, *, age_days: float = 1, **kw) -> MemoryCandidate:
    return MemoryCandidate(
        record_id=f"m{index}", text=text, updated_at=NOW - timedelta(days=age_days), **kw
    )


def _noise(count: int) -> list[MemoryCandidate]:
    return [
        _record(i, f"note_{i}=unrelated household detail number {i} about errands")
        for i in range(count)
    ]


def test_small_stores_are_returned_whole_within_bounds() -> None:
    records = [_record(1, "dog_name=Max"), _record(2, "city=Austin")]
    selection = select_memories("hello", records, now=NOW)
    assert [r.text for r in selection.records] == ["dog_name=Max", "city=Austin"]


@pytest.mark.parametrize("count", [100, 1_000, 10_000])
def test_large_stores_stay_within_record_and_token_bounds(count) -> None:
    records = _noise(count) + [
        _record(count + 1, "project_falcon_deadline=the falcon launch review is on friday"),
    ]
    started = time.perf_counter()
    selection = select_memories("When is the falcon launch review?", records, now=NOW)
    elapsed = time.perf_counter() - started
    assert len(selection.records) <= DEFAULT_MAX_RECORDS
    assert selection.tokens_used <= DEFAULT_MAX_TOKENS
    assert selection.records[0].text.startswith("project_falcon_deadline")
    assert selection.considered == count + 1
    assert elapsed < 10  # generous deterministic bound, not a latency claim


def test_relevance_beats_recency_and_recency_breaks_ties() -> None:
    old_relevant = _record(1, "gate_code_note=garage keypad battery replaced", age_days=200)
    new_irrelevant = _record(2, "lunch=ate soup", age_days=0)
    selection = select_memories(
        "garage keypad", [new_irrelevant, old_relevant], now=NOW, max_records=1
    )
    assert selection.records == (old_relevant,)
    a = _record(3, "coffee=black", age_days=90)
    b = _record(4, "coffee preference=oat latte", age_days=1)
    tie = select_memories("coffee", [a, b], now=NOW, max_records=1)
    assert tie.records == (b,)


def test_corrections_and_duplicates() -> None:
    corrected = _record(1, "car=red sedan", superseded_by="m2")
    correction = _record(2, "car=blue truck", age_days=0)
    duplicate_old = _record(3, "car=blue truck", age_days=10)
    selection = select_memories("car", [corrected, correction, duplicate_old], now=NOW)
    assert [r.record_id for r in selection.records] == ["m2"]


def test_explicit_statements_rank_above_inferred() -> None:
    inferred = _record(1, "wake_time=probably 6am", explicit=False)
    stated = _record(2, "wake_time=7am", explicit=True)
    selection = select_memories("wake time", [inferred, stated], now=NOW, max_records=1)
    assert selection.records == (stated,)


def test_budget_shrinks_for_small_context_windows() -> None:
    assert memory_budget() == DEFAULT_MAX_TOKENS
    assert memory_budget(context_window=4096) == 614
    records = [_record(i, "x" * 600 + f" topic{i}") for i in range(8)]
    selection = select_memories("topic1", records, now=NOW, context_window=2048)
    assert selection.tokens_used <= 307
    assert selection.dropped_for_budget > 0


def test_incremental_estimate_matches_full_render_at_every_budget() -> None:
    records = [
        _record(1, " topic=starts and ends with space "),
        _record(2, "topic=alpha\t  beta", explicit=False),
        _record(3, "topic=\u732b\u202f\U0001f43e"),
        _record(4, "topic=" + "x" * 40, explicit=False),
        _record(5, "\n topic=[]; last\r\n"),
        _record(6, " topic=final; ", explicit=False),
        _record(7, "topic=older correction", superseded_by="m3"),
    ]

    def count_full_block(text: str) -> int:
        return conservative_token_count(text)

    for cap in range(401):
        arguments = {"now": NOW, "prompt_user_id": "alice", "max_tokens": cap}
        assert select_memories(
            "topic", records, count_tokens=conservative_token_count, **arguments
        ) == select_memories("topic", records, count_tokens=count_full_block, **arguments)


def test_oversized_records_are_skipped_not_truncated() -> None:
    huge = _record(1, "essay=" + "word " * 2000)
    small = _record(2, "essay_title=short")
    selection = select_memories("essay", [huge, small], now=NOW)
    assert selection.records == (small,)


def test_token_estimate_is_conservative() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("one two three") >= 3
    assert estimate_tokens("a" * 30) == 10


class _Settings:
    # REV-08: limits come from the real declared ``context_budget`` group.
    context_budget = ContextBudgetConfig(
        memory_max_records=3,
        memory_max_tokens=1500,
        model_context_windows={"transformers:*": 32768},
    )
    llm_provider = "transformers"
    llm_model = "synthetic-test-model"
    llm_max_tokens = 256


def test_context_builder_injects_only_selected_facts(monkeypatch) -> None:
    facts = {f"fact_{i}": f"value {i}" for i in range(50)}
    facts["favorite_team"] = "Dallas Mavericks"
    monkeypatch.setattr("rex.user_facts.recall_all", lambda uid: dict(facts))
    builder = ContextBuilder(_Settings(), [], "alice")
    package = builder.build("Which favorite team do I follow?", active_user_id="alice")
    memory_messages = [
        m["content"] for m in package.messages if m["content"].startswith("[Remembered facts")
    ]
    assert len(memory_messages) == 1
    rendered = memory_messages[0]
    assert "favorite_team=Dallas Mavericks" in rendered
    assert rendered.count("=") <= 3
    assert "[Remembered facts" in package.prompt


def test_context_builder_reads_no_facts_without_identity(monkeypatch) -> None:
    called = []
    monkeypatch.setattr("rex.user_facts.recall_all", lambda uid: called.append(uid) or {})
    builder = ContextBuilder(_Settings(), [], None)
    package = builder.build("hello")
    assert called == []
    assert not any("[Remembered facts" in m["content"] for m in package.messages)


@pytest.mark.parametrize("fit", ["none", "two"])
def test_budget_includes_the_memory_label_and_separators(monkeypatch, fit) -> None:
    facts = {"favorite_team": "Owls", "home_city": "Austin", "dog_name": "Max"}
    monkeypatch.setattr("rex.user_facts.recall_all", lambda uid: facts)
    # Cap the memory tokens at exactly the rendered two-fact block, label and
    # separators included, or below the label alone.
    two = "[Remembered facts about alice: favorite_team=Owls; home_city=Austin]"
    cap = conservative_token_count(two) if fit == "two" else 5
    budget = ModelContextBudget(
        provider="transformers",
        model="synthetic",
        context_window=100_000,
        output_reserve=256,
        memory_max_records=8,
        memory_max_tokens=cap,
        window_source="declared",
    )

    package = ContextBuilder(_Settings(), [], "alice").build(
        "Which favorite team do I follow?", active_user_id="alice", model_budget=budget
    )
    memory_messages = [
        message["content"]
        for message in package.messages
        if message["content"].startswith("[Remembered facts")
    ]

    if fit == "none":
        assert memory_messages == []
        assert "[Remembered facts" not in package.prompt
        assert package.omitted.get("memory") == 3
    else:
        (rendered,) = memory_messages
        assert rendered in package.prompt
        assert "favorite_team=Owls" in rendered
        assert rendered.count("=") == 2
        assert conservative_token_count(rendered) <= cap


def test_structured_memory_is_ranked_with_current_private_facts(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("rex.memory._DATA_DIR", tmp_path / "memory")
    monkeypatch.setattr("rex.user_facts.recall_all", lambda _: {"city": "fixture-city"})
    owner = LongTermMemory(user_id="alice")
    owner.add_entry("user_preferences", {"project_falcon": "fixture-release"})
    owner.add_entry("facts", {"security": "sensitive-fixture"}, sensitive=True)
    owner.add_entry("facts", {"outdated": "expired-fixture"}, expires_in=timedelta(seconds=-1))
    owner.add_entry("conversation_context", {"project_falcon": "history-fixture"})
    LongTermMemory(user_id="bob").add_entry("facts", {"project_falcon": "other-owner-fixture"})
    policy = ContextSourcePolicyStore(tmp_path / "policy")
    policy.register_source(
        STRUCTURED_MEMORY_SOURCE_ID,
        ContextSourceType.MEMORY,
        owner_user_id="alice",
        context_enabled=True,
    )
    request = ContextCacheRequest(
        "alice",
        TurnScope.USER,
        AuthorizationSnapshotRef("policy", "permissions"),
        "transformers",
        "synthetic-test-model",
    )
    builder = ContextBuilder(_Settings(), [], None, source_policy_store=policy)
    budget = replace(builder.resolve_budget(), memory_max_records=1)

    def build():
        return builder.build(
            "What is project falcon?",
            active_user_id="alice",
            cache_request=request,
            model_budget=budget,
        )

    original = build()
    assert "fixture-release" in original.prompt
    assert any("fixture-release" in message["content"] for message in original.messages)
    for excluded in (
        "sensitive-fixture",
        "expired-fixture",
        "history-fixture",
        "other-owner-fixture",
        "fixture-city",
    ):
        assert excluded not in original.prompt
    owner.forget(next(entry.entry_id for entry in owner.search(category="user_preferences")))
    owner.add_entry("user_preferences", {"project_falcon": "replacement-fixture"})
    updated = build()
    assert "replacement-fixture" in updated.prompt
    assert "fixture-release" not in updated.prompt


def test_structured_memory_reads_require_current_explicit_local_policy(
    tmp_path, monkeypatch
) -> None:
    policy = ContextSourcePolicyStore(tmp_path / "policy")
    builder = ContextBuilder(_Settings(), [], None, source_policy_store=policy)
    request = ContextCacheRequest(
        "alice",
        TurnScope.USER,
        AuthorizationSnapshotRef("policy", "permissions"),
        "transformers",
        "synthetic-test-model",
    )
    monkeypatch.setattr(
        LongTermMemory, "read_context_entries", lambda **_: pytest.fail("private memory was read")
    )
    builder.build("read", active_user_id="alice", cache_request=request)
    policy.register_source(
        STRUCTURED_MEMORY_SOURCE_ID,
        ContextSourceType.MEMORY,
        owner_user_id="alice",
        context_enabled=True,
    )
    builder.build("read", active_user_id="bob", cache_request=request)
    builder.build(
        "read", active_user_id="alice", cache_request=replace(request, model_provider="openai")
    )
    builder.build(
        "read",
        active_user_id="alice",
        cache_request=request,
        model_budget=replace(builder.resolve_budget(), provider="openai"),
    )
    policy.set_context_enabled("alice", STRUCTURED_MEMORY_SOURCE_ID, False)
    builder.build("read", active_user_id="alice", cache_request=request)


def test_structured_memory_context_read_leaves_legacy_store_unmigrated(
    tmp_path, monkeypatch
) -> None:
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    original = legacy / "long_term_memory.json"
    original.write_text('{"entries":[]}', encoding="utf-8")
    monkeypatch.setattr("rex.memory._DATA_DIR", legacy)
    assert LongTermMemory.read_context_entries(user_id="default") == ()
    assert original.read_text(encoding="utf-8") == '{"entries":[]}'
    assert not (legacy / "default").exists()


@pytest.mark.parametrize("redirect_loop", [False, True])
def test_structured_memory_omits_rows_if_path_redirects_during_open(
    tmp_path, monkeypatch, caplog, redirect_loop
):
    monkeypatch.setattr("rex.memory._DATA_DIR", tmp_path / "memory")
    owner = LongTermMemory(user_id="alice")
    owner.add_entry("facts", {"project": "owner-fixture"})
    other = LongTermMemory(user_id="bob")
    other.add_entry("facts", {"project": "foreign-fixture"})
    path = owner.storage_path
    real_open = type(path).open
    real_resolve = type(path).resolve
    redirected = False

    def opened(candidate, *args, **kwargs):
        nonlocal redirected
        if candidate == path:
            redirected = True
            return real_open(other.storage_path, *args, **kwargs)
        return real_open(candidate, *args, **kwargs)

    def resolved(candidate, *args, **kwargs):
        if candidate == path and redirected:
            if redirect_loop:
                raise RuntimeError("symlink loop")
            return real_resolve(other.storage_path, *args, **kwargs)
        return real_resolve(candidate, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", opened)
    monkeypatch.setattr(type(path), "resolve", resolved)
    assert LongTermMemory.read_context_entries(user_id="alice") == ()
    assert redirected
    assert "foreign-fixture" not in caplog.text


@pytest.mark.parametrize("redirect_loop", [False, True])
def test_procedure_context_withholds_a_snapshot_redirected_during_open(
    tmp_path, monkeypatch, redirect_loop
):
    store = ProceduralMemory(base_dir=tmp_path)
    procedure = seed_verified_procedure(
        store,
        lifecycle_from_legacy_status("verified", action_id="fixture-action"),
        ProcedureDefinition(
            name="Fixture procedure",
            capabilities=("fixture.read",),
            steps=("fixture.read",),
            version="1",
            dependency_fingerprint="fixture-v1",
        ),
        owner_id="alice",
        scope=ProcedureScope.USER,
    )
    assert store.read_context_entries(user_id="alice") == (procedure,)
    path = tmp_path / "users" / "alice" / "procedures.json"
    alternate = tmp_path / "alternate.json"
    alternate.write_bytes(path.read_bytes())
    real_open = type(path).open
    real_resolve = type(path).resolve
    redirected = False

    def opened(candidate, *args, **kwargs):
        nonlocal redirected
        if candidate == path:
            redirected = True
            return real_open(alternate, *args, **kwargs)
        return real_open(candidate, *args, **kwargs)

    def resolved(candidate, *args, **kwargs):
        if candidate == path and redirected:
            if redirect_loop:
                raise RuntimeError("synthetic redirect loop")
            return real_resolve(alternate, *args, **kwargs)
        return real_resolve(candidate, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", opened)
    monkeypatch.setattr(type(path), "resolve", resolved)
    with pytest.raises(ProcedureStoreError):
        store.read_context_entries(user_id="alice")
    assert redirected


def test_procedure_dependency_digest_is_order_independent_and_requires_versions():
    from rex.capabilities.registry import Capability, procedure_dependency_fingerprint
    from rex.tools.registry import get_default_registry

    tool = get_default_registry().get("time_now")
    assert tool is not None
    clock = tool.to_capability()
    assert clock.procedure_version is not None
    option = Capability("fixture.read", "Synthetic second dependency", procedure_version="1")
    original = procedure_dependency_fingerprint([clock, option])
    assert original == procedure_dependency_fingerprint([option, clock])
    assert original != procedure_dependency_fingerprint([clock])
    changed = replace(option, procedure_version="2")
    unversioned = replace(option, procedure_version=None)
    assert original != procedure_dependency_fingerprint([clock, changed])
    assert procedure_dependency_fingerprint([clock, unversioned]) is None


def test_verified_procedure_names_enter_only_opted_in_ranked_local_context(tmp_path, monkeypatch):
    from rex.capabilities.registry import (
        Capability,
        CapabilityRegistry,
        procedure_dependency_fingerprint,
    )
    from rex.permissions import get_permissions, grant_permission, revoke_permission

    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(tmp_path / "household"))
    monkeypatch.setattr("rex.user_facts.recall_all", lambda _: {"city": "city-fixture"})
    registry = CapabilityRegistry()
    capability_id = "fixture.read"
    capability = Capability(
        capability_id,
        "Synthetic procedure dependency",
        required_permissions=("ha_control",),
        procedure_version="1",
    )
    fingerprint = procedure_dependency_fingerprint([capability])
    assert fingerprint is not None
    registry.register(capability)
    monkeypatch.setattr("rex.capabilities.registry.get_capability_registry", lambda: registry)
    current = datetime.now(UTC)
    clock = current - timedelta(days=8)
    memory = ProceduralMemory(clock=lambda: clock)

    def learn(
        name,
        owner="alice",
        scope=ProcedureScope.USER,
        operation=ToolOperation.READ,
        permissions=(),
        dependency_fingerprint=fingerprint,
    ):
        return seed_verified_procedure(
            memory,
            lifecycle_from_legacy_status("verified", action_id=f"test-{name}"),
            ProcedureDefinition(
                name=name,
                description="private description fixture",
                capabilities=("fixture.read",),
                steps=("fixture.read",),
                required_permissions=permissions,
                operation=operation,
                version="1",
                dependency_fingerprint=dependency_fingerprint,
            ),
            owner_id=owner,
            scope=scope,
        )

    learn("Stale falcon")
    clock = current
    active = learn("Falcon inventory", permissions=("computer_control",))
    learn("Bluebird inventory")
    legacy = learn("Legacy falcon inventory", dependency_fingerprint="legacy-opaque-label")
    revoked = learn("Revoked falcon")
    memory.revoke(revoked.procedure_id, requester_user_id="alice")
    learn("Household falcon", scope=ProcedureScope.HOUSEHOLD)
    learn("Other owner falcon", owner="bob")
    learn("Mutation falcon", operation=ToolOperation.MUTATION)
    updated = (tmp_path / "users" / "alice" / "procedures.json").read_bytes()
    policy = ContextSourcePolicyStore(tmp_path / "policy")
    request = ContextCacheRequest(
        "alice",
        TurnScope.USER,
        AuthorizationSnapshotRef("policy", "permissions"),
        "transformers",
        "synthetic-test-model",
    )
    builder = ContextBuilder(_Settings(), [], None, source_policy_store=policy)
    budget = replace(builder.resolve_budget(), memory_max_records=1)

    def build(context=request, user="alice"):
        return builder.build(
            "What about falcon inventory?",
            active_user_id=user,
            cache_request=context,
            model_budget=budget,
        ).prompt

    assert '"Falcon inventory"' not in build()
    policy.register_source(
        PROCEDURAL_MEMORY_SOURCE_ID,
        ContextSourceType.MEMORY,
        owner_user_id="alice",
        context_enabled=True,
    )
    assert '"Falcon inventory"' not in build()
    grant_permission("bob", "computer_control")
    assert '"Falcon inventory"' not in build()
    grant_permission("alice", "computer_control")
    assert '"Falcon inventory"' not in build()
    grant_permission("alice", "ha_control")
    prompt = build()
    assert 'Previously verified read-only procedure name: "Falcon inventory"' in prompt
    for excluded in (
        "Stale falcon",
        legacy.name,
        "Revoked falcon",
        "Household falcon",
        "Other owner falcon",
        "Mutation falcon",
        "private description fixture",
        "fixture.read",
        "city-fixture",
        active.provenance.verification_id,
    ):
        assert excluded not in prompt
    assert '"Falcon inventory"' not in build(replace(request, model_provider="openai"))
    assert '"Falcon inventory"' not in build(user="bob")

    for unavailable in (
        replace(capability, enabled=False),
        replace(capability, read_capable=False),
        replace(capability, health="unavailable"),
        replace(capability, integration_state="unavailable"),
        replace(capability, integration_state="unconfigured"),
        replace(capability, operation="mutation"),
        replace(capability, risk="sensitive"),
        replace(capability, source="openclaw", procedure_version=None),
        replace(capability, procedure_version=None),
    ):
        registry.unregister(capability_id)
        registry.register(unavailable)
        assert '"Falcon inventory"' not in build()
    registry.unregister(capability_id)
    assert '"Falcon inventory"' not in build()
    registry.register(capability)
    assert '"Falcon inventory"' in build()
    revoke_permission("alice", "ha_control")
    assert '"Falcon inventory"' not in build()
    grant_permission("alice", "ha_control")
    assert '"Falcon inventory"' in build()

    for changed in (
        replace(capability, input_schema={"location": "string"}),
        replace(capability, procedure_version="2"),
        replace(capability, required_permissions=()),
    ):
        registry.register(changed, replace=True)
        prompt = build()
        assert '"Falcon inventory"' not in prompt
        assert legacy.name not in prompt
    registry.register(capability, replace=True)
    assert '"Falcon inventory"' in build()

    # Description and transient health updates do not change the reviewed contract.
    registry.register(replace(capability, description="Renamed", health="healthy"), replace=True)
    assert '"Falcon inventory"' in build()
    registry.register(capability, replace=True)

    # Permissions can block on storage while capability state is refreshed.
    with monkeypatch.context() as policy_refresh:

        def permissions_during_capability_change(user_id):
            granted = get_permissions(user_id)
            registry.update_runtime_state(capability_id, enabled=False)
            return granted

        policy_refresh.setattr(
            "rex.permissions.get_permissions", permissions_during_capability_change
        )
        assert '"Falcon inventory"' not in build()
    registry.update_runtime_state(capability_id, enabled=True)
    assert '"Falcon inventory"' in build()

    scoped_builder = ContextBuilder(
        _Settings(), [], None, source_policy_store=policy, capability_registry=CapabilityRegistry()
    )
    scoped_prompt = scoped_builder.build(
        "What about falcon inventory?",
        active_user_id="alice",
        cache_request=request,
        model_budget=budget,
    ).prompt
    assert '"Falcon inventory"' not in scoped_prompt

    with monkeypatch.context() as outage:
        from sqlite3 import OperationalError

        def unavailable(_):
            raise OperationalError("private diagnostic fixture")

        outage.setattr("rex.permissions.get_permissions", unavailable)
        assert '"Falcon inventory"' not in build()
    assert (tmp_path / "users" / "alice" / "procedures.json").read_bytes() == updated
    revoke_permission("alice", "computer_control")
    assert '"Falcon inventory"' not in build()
    assert (
        "Bluebird inventory"
        in builder.build(
            "Bluebird inventory",
            active_user_id="alice",
            cache_request=request,
            model_budget=budget,
        ).prompt
    )
    policy.set_context_enabled("alice", PROCEDURAL_MEMORY_SOURCE_ID, False)
    assert '"Falcon inventory"' not in build()

    policy.set_context_enabled("alice", PROCEDURAL_MEMORY_SOURCE_ID, True)
    grant_permission("alice", "computer_control")

    def permissions_during_procedure_revocation(user_id):
        granted = get_permissions(user_id)
        memory.revoke(active.procedure_id, requester_user_id="alice")
        return granted

    with monkeypatch.context() as changed_procedure:
        changed_procedure.setattr(
            "rex.permissions.get_permissions", permissions_during_procedure_revocation
        )
        assert '"Falcon inventory"' not in build()
