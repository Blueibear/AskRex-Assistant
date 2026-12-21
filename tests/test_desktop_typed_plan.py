"""Exercise the desktop command's authority through a real turn and tool lifecycle."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rex.actions import desktop_plan
from rex.actions.plan_approvals import PlanApprovalLedger
from rex.actions.plan_journal import JOURNAL_SCHEMA_VERSION
from rex.actions.typed_plan import TYPED_PLAN_SCHEMA
from rex.assistant_errors import ConfigurationError
from rex.config import AppConfig
from rex.llm_client import GenerationConfig
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.events import EventKind
from rex.runtime.invocation import turn_invocation
from rex.runtime.turn import TurnSource
from rex.tools import windows_settings
from rex.tools.registry import Tool, ToolRegistry


def _document(*steps):
    return json.dumps(
        {"schema": TYPED_PLAN_SCHEMA, "objective": "untrusted restatement", "steps": steps}
    )


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    calls = []
    state = SimpleNamespace(
        epoch="visit-a", reads=[], permissions={"computer_control"}, calls=calls, cpu=12.5
    )

    def read_cpu():
        state.reads.append("cpu")
        return {"usage_percent": state.cpu, "unreviewed": "private detail"}

    def read_memory():
        state.reads.append("memory")
        return {"percent": 45}

    registry = ToolRegistry()
    for name, handler, field, label in (
        ("get_cpu_usage", read_cpu, "usage_percent", "CPU usage"),
        ("get_memory_usage", read_memory, "percent", "Memory usage"),
    ):
        monkeypatch.setitem(desktop_plan._READS, name, (handler, field, label))
        registry.register(
            Tool(
                name,
                label,
                [],
                [],
                handler,
                requires_identity=True,
                required_permissions=("computer_control",),
            )
        )
    registry.register(
        Tool(
            "set_volume",
            "Write",
            [],
            [],
            windows_settings.set_volume,
            operation="mutation",
            requires_identity=True,
            required_permissions=("computer_control",),
            required_args=("level",),
            input_schema={"level": "integer 0-100"},
            verifier=windows_settings.verify_volume_mutation,
        )
    )
    monkeypatch.setattr(
        windows_settings, "_run_ps", lambda _script, **_kwargs: pytest.fail("write dispatched")
    )
    monkeypatch.setattr(desktop_plan, "get_default_registry", lambda: registry)
    monkeypatch.setattr(desktop_plan, "get_desktop_owner_snapshot", lambda: ("owner", state.epoch))
    monkeypatch.setattr(desktop_plan, "get_permissions", lambda owner: state.permissions)
    monkeypatch.setattr("rex.permissions.get_permissions", lambda owner: state.permissions)

    state.settings = SimpleNamespace(
        typed_plans_enabled=True,
        llm_provider="transformers",
        llm_routing_mode="local_only",
        llm_model=str(tmp_path),
    )
    state.on_generate = lambda: None
    state.answer = _document(
        {"id": "cpu", "tool": "get_cpu_usage"},
        {"id": "memory", "tool": "get_memory_usage", "after": ["cpu"]},
    )

    def generate(*, prompt, config):
        assert config.max_new_tokens == 512
        calls.append(prompt)
        state.on_generate()
        return state.answer

    def create_model(*, config, provider, model, local_files_only):
        assert config is state.settings and provider == "transformers"
        assert model == str(tmp_path) and local_files_only is True
        return SimpleNamespace(generation=GenerationConfig(1024, 0.1, 1.0, 0, 0), generate=generate)

    monkeypatch.setattr(desktop_plan, "LanguageModel", create_model)
    state.registry = registry
    state.visit = desktop_plan.desktop_plan_visit("owner", "visit-a")
    state.events = []
    return state


def _run(pilot, source=TurnSource.ELECTRON):
    with turn_invocation(source):
        return asyncio.run(
            desktop_plan.run_desktop_plan(
                "Check CPU and memory",
                owner="owner",
                settings=pilot.settings,
                is_current=pilot.visit,
                event_observer=pilot.events.append,
            )
        )


def test_desktop_plan_reports_reviewed_values_from_a_single_model_call(pilot):
    reply = _run(pilot)
    assert reply.splitlines() == ["Plan completed.", "CPU usage: 12.5%.", "Memory usage: 45%."]
    assert pilot.reads == ["cpu", "memory"]
    [prompt] = pilot.calls
    assert "get_cpu_usage" in prompt and "set_volume" not in prompt
    assert pilot.events[-1].kind is EventKind.COMPLETED
    assert all("private detail" not in str(event.details) for event in pilot.events)


@pytest.mark.parametrize("source", [TurnSource.MOBILE, TurnSource.VOICE, TurnSource.CLI])
def test_plan_requires_explicit_desktop_origin(pilot, source):
    with pytest.raises(PermissionError):
        _run(pilot, source)
    assert not pilot.calls and not pilot.reads


@pytest.mark.parametrize("withdraw_when", ["before", "during_model", "at_handler"])
def test_expired_visit_stops_access_and_delivery(pilot, monkeypatch, withdraw_when):
    def withdraw():
        pilot.epoch = "visit-b"

    if withdraw_when == "before":
        withdraw()
    elif withdraw_when == "during_model":
        pilot.on_generate = withdraw
    else:
        import rex.tools.execution as execution

        original = execution.ToolExecutionLifecycle.execute

        def execute(self, *args, **kwargs):
            guard = kwargs["before_read"]

            def revoke_then_check():
                withdraw()
                guard()

            kwargs["before_read"] = revoke_then_check
            return original(self, *args, **kwargs)

        monkeypatch.setattr(execution.ToolExecutionLifecycle, "execute", execute)

    with pytest.raises(TurnCancelledError, match="desktop_visit_ended"):
        _run(pilot)
    assert not pilot.reads
    assert len(pilot.calls) == int(withdraw_when != "before")
    assert pilot.events[-1].kind is EventKind.CANCELLED


@pytest.mark.parametrize(
    "case", ["disabled", "cloud", "revoked", "replacement", "write", "arguments"]
)
def test_desktop_plan_rejects_out_of_scope_model_and_tool_use(pilot, case):
    if case == "disabled":
        pilot.settings.typed_plans_enabled = False
    elif case == "cloud":
        pilot.settings.llm_routing_mode = "cloud_only"
    elif case == "revoked":
        pilot.on_generate = pilot.permissions.clear
    elif case == "replacement":
        pilot.on_generate = lambda: pilot.registry.register(
            Tool(
                "get_cpu_usage",
                "Replacement",
                [],
                [],
                lambda: pytest.fail("replacement dispatched"),
            ),
            replace=True,
        )
    elif case == "write":
        pilot.answer = _document({"id": "write", "tool": "set_volume"})
    else:
        pilot.answer = _document(
            {"id": "read", "tool": "get_cpu_usage", "args": {"unexpected": True}}
        )
    result = _run(pilot)
    assert "completed" not in result
    assert not pilot.reads
    assert len(pilot.calls) == int(case not in {"disabled", "cloud"})


def test_command_and_owner_generation_are_explicit(pilot):
    assert desktop_plan.desktop_plan_objective("/plan  check CPU") == "check CPU"
    assert desktop_plan.desktop_plan_objective("/plan") == ""
    assert desktop_plan.desktop_plan_objective("/planning isn't the command") is None
    assert not desktop_plan.desktop_plan_visit("other-owner", "visit-a")()
    assert not desktop_plan.desktop_plan_visit("owner", None)()
    assert pilot.visit()
    pilot.epoch = "visit-c"
    assert not pilot.visit()


@pytest.mark.parametrize("replace_when", ["during_model", "at_handler"])
def test_desktop_plan_refuses_replaced_registration_even_with_same_handler(
    pilot, monkeypatch, replace_when
):
    import rex.tools.execution as execution

    original_tool = pilot.registry.get("get_cpu_usage")
    assert original_tool is not None

    def replace_registration():
        pilot.registry.register(replace(original_tool), replace=True)

    if replace_when == "during_model":
        pilot.on_generate = replace_registration
    else:
        original_execute = execution.ToolExecutionLifecycle.execute

        def execute(self, *args, **kwargs):
            replace_registration()
            return original_execute(self, *args, **kwargs)

        monkeypatch.setattr(execution.ToolExecutionLifecycle, "execute", execute)

    assert "CPU usage: 12.5%" not in _run(pilot)
    assert not pilot.reads


@pytest.mark.parametrize("malformed", ["The answer is not JSON", "\ud800"])
def test_plan_repairs_one_malformed_answer_without_echoing_it(pilot, malformed):
    valid = pilot.answer

    def answer():
        pilot.answer = malformed if len(pilot.calls) == 1 else valid

    pilot.on_generate = answer
    assert "Plan completed." in _run(pilot)
    assert pilot.reads == ["cpu", "memory"]
    assert len(pilot.calls) == 2
    assert malformed not in pilot.calls[-1]


def test_plan_stops_after_a_second_malformed_answer(pilot):
    pilot.answer = "invalid"
    assert "could not prepare" in _run(pilot)
    assert len(pilot.calls) == 2
    assert not pilot.reads


def test_plan_does_not_replan_after_tool_access_changes(pilot):
    def revoke():
        pilot.permissions.clear()
        pilot.answer = "invalid"

    pilot.on_generate = revoke
    assert "could not prepare" in _run(pilot)
    assert len(pilot.calls) == 1
    assert not pilot.reads


def test_plan_withholds_results_when_permission_ends_after_the_read(pilot, monkeypatch):
    import rex.tools.execution as execution

    original = execution.ToolExecutionLifecycle.execute

    def execute(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        pilot.permissions.clear()
        return result

    monkeypatch.setattr(execution.ToolExecutionLifecycle, "execute", execute)
    assert _run(pilot) == "Computer diagnostics are no longer authorized."
    assert len(pilot.calls) == 1
    assert pilot.reads == ["cpu"]


@pytest.mark.parametrize("streaming", [False, True])
def test_desktop_chat_bridges_route_the_explicit_command(pilot, monkeypatch, capsys, streaming):
    import rex
    from bridge import rex_chat_bridge, rex_chat_stream_bridge

    monkeypatch.setattr(rex, "settings", pilot.settings)
    script = rex_chat_stream_bridge if streaming else rex_chat_bridge
    monkeypatch.setattr(sys, "argv", [script.__file__])
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "message": "/plan CPU and memory",
                    "user": "owner",
                    "data_scope": "private",
                    "selection_epoch": "visit-a",
                }
            )
        ),
    )
    script.main()
    payloads = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    reply = (
        next(item["token"] for item in payloads if item["type"] == "token")
        if streaming
        else payloads[0]["reply"]
    )
    assert "CPU usage: 12.5%" in reply
    assert pilot.reads == ["cpu", "memory"]


@pytest.mark.parametrize("streaming", [False, True])
def test_explicit_plan_does_not_open_conversation_history(pilot, monkeypatch, capsys, streaming):
    import rex
    from bridge import rex_chat_bridge, rex_chat_stream_bridge

    def unexpected_history(*_args, **_kwargs):
        pytest.fail("The private history store was opened before plan admission")

    monkeypatch.setattr(rex, "settings", pilot.settings)
    monkeypatch.setattr("rex.history_store.HistoryStore", unexpected_history)
    script = rex_chat_stream_bridge if streaming else rex_chat_bridge
    monkeypatch.setattr(sys, "argv", [script.__file__])
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "message": "/plan CPU and memory",
                    "user": "owner",
                    "data_scope": "private",
                    "selection_epoch": "visit-a",
                    "conversation_id": "unrelated-chat",
                }
            )
        ),
    )

    script.main()
    assert "CPU usage: 12.5%" in capsys.readouterr().out
    assert pilot.reads == ["cpu", "memory"]


def test_transformers_loader_uses_local_safe_weights_for_planning_and_local_only(
    monkeypatch, tmp_path
):
    from rex import llm_client
    from rex.runtime.warm import reset_global_warm_runtime

    requests = []
    routed_model = "synthetic/routed"
    missing_assets = {routed_model}

    def tokenizer(path, **options):
        requests.append(("tokenizer", path, options))
        if path in missing_assets:
            raise OSError("synthetic missing tokenizer")
        return SimpleNamespace(pad_token_id=0)

    def weights(path, **options):
        requests.append(("weights", path, options))
        return object()

    fake_transformers = SimpleNamespace(
        AutoTokenizer=SimpleNamespace(from_pretrained=tokenizer),
        AutoModelForCausalLM=SimpleNamespace(from_pretrained=weights),
        pipeline=lambda *_args, **_kwargs: object(),
    )
    fake_torch = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False))
    monkeypatch.setattr(llm_client, "TORCH_AVAILABLE", True)
    monkeypatch.setattr(llm_client, "TRANSFORMERS_AVAILABLE", True)
    monkeypatch.setattr(
        llm_client,
        "import_module",
        lambda name: fake_torch if name == "torch" else fake_transformers,
    )
    reset_global_warm_runtime()
    try:
        assert llm_client.TransformersStrategy(str(tmp_path)).pipeline is not None
        assert (
            llm_client.TransformersStrategy(str(tmp_path), local_files_only=True).pipeline
            is not None
        )
        assert requests == [
            ("tokenizer", str(tmp_path), {}),
            ("weights", str(tmp_path), {}),
            ("tokenizer", str(tmp_path), {"local_files_only": True, "trust_remote_code": False}),
            (
                "weights",
                str(tmp_path),
                {"local_files_only": True, "trust_remote_code": False, "use_safetensors": True},
            ),
        ]
        requests.clear()
        configured_model = "synthetic/configured"
        config = AppConfig(
            llm_provider="transformers", llm_model=configured_model, llm_routing_mode="local_only"
        )
        model = llm_client.LanguageModel(config)
        offline_options = {"local_files_only": True, "trust_remote_code": False}
        weight_options = {**offline_options, "use_safetensors": True}
        assert model.agent_model_resident_state() == "ready"
        assert requests == [
            ("tokenizer", configured_model, offline_options),
            ("weights", configured_model, weight_options),
        ]
        route = model.set_request_model(routed_model)
        requests.clear()
        try:
            with pytest.raises(ConfigurationError, match="tokenizer and safetensors"):
                model._strategy_for_request()
            assert requests == [("tokenizer", routed_model, offline_options)]
            missing_assets.clear()
            model._strategy_for_request()
            assert requests[1:] == [
                ("tokenizer", routed_model, offline_options),
                ("weights", routed_model, weight_options),
            ]
        finally:
            model.reset_request_model(route)
        assert model.active_model_name() == configured_model
    finally:
        reset_global_warm_runtime()


# Resident Core runner (run_core_desktop_plan)


def _core_context(source=TurnSource.ELECTRON):
    from rex.runtime.turn import (
        AuthorizationSnapshotRef,
        IdentityResolution,
        ResponseMode,
        TurnContext,
        TurnScope,
    )

    return TurnContext.create(
        user_id="owner",
        scope=TurnScope.USER,
        source=source,
        device_id=None,
        response_mode=ResponseMode.SCREEN,
        authorization=AuthorizationSnapshotRef("rex-policy:test", "rex-permissions:test"),
        identity_resolution=IdentityResolution.EXPLICIT,
        timeout_seconds=60,
    )


def _core_run(
    pilot,
    tmp_path,
    monkeypatch,
    *,
    context=None,
    current=None,
    confirm=None,
    objective="Check CPU and memory",
):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    prompts = []

    def review(preview):
        prompts.append(preview)
        return confirm(preview) if confirm else True

    reply = desktop_plan.run_core_desktop_plan(
        context or _core_context(),
        objective=objective,
        settings=pilot.settings,
        confirm=review,
        is_current_visit=current or pilot.visit,
    )
    return reply, prompts


def test_core_runner_reports_reviewed_reads_without_prompting(pilot, tmp_path, monkeypatch):
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch)

    assert reply.splitlines() == ["Plan completed.", "CPU usage: 12.5%.", "Memory usage: 45%."]
    assert pilot.reads == ["cpu", "memory"] and prompts == []
    assert (tmp_path / "users" / "owner" / "plans" / "approvals.sqlite3").is_file()


@pytest.mark.parametrize("args", [{}, {"level": True}, {"level": 101}, {"level": 42, "other": 1}])
def test_core_runner_refuses_invalid_volume_without_review(pilot, tmp_path, monkeypatch, args):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    pilot.answer = _document({"id": "write", "tool": "set_volume", "args": args})

    reply, prompts = _core_run(pilot, tmp_path, monkeypatch)

    assert prompts == [] and pilot.reads == []
    assert "System volume: blocked." in reply


@pytest.mark.parametrize("observed", ["42", "41", ""])
def test_core_volume_requires_review_and_an_independent_readback(
    pilot, tmp_path, monkeypatch, observed
):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    monkeypatch.setattr(windows_settings, "_IS_WINDOWS", True)
    pilot.answer = _document({"id": "write", "tool": "set_volume", "args": {"level": 42}})
    calls = []

    def provider(script, *, timeout=None):
        is_write = ".SetMasterVolumeLevelScalar(" in script
        calls.append("set" if is_write else "read")
        if not is_write:
            assert timeout == 10
        return "42" if is_write else observed

    def confirm(preview):
        assert not calls
        document = json.loads(preview)
        assert document["arguments"] == {"level": 42}
        assert document["success"] == {
            "target": "windows_default_audio_output",
            "expected_percent": 42,
            "evidence": "independent_windows_readback",
            "readback_timeout_seconds": 10,
        }
        return True

    monkeypatch.setattr(windows_settings, "_run_ps", provider)
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, confirm=confirm)

    assert len(prompts) == 1 and calls == ["set", "read"]
    assert (tmp_path / "users" / "owner" / "plans" / "journal.sqlite3").is_file()
    if observed == "42":
        assert "System volume verified at 42%." in reply
    else:
        assert "Plan attempted unverified." in reply and "verified at" not in reply


def test_core_volume_refuses_a_success_condition_changed_after_review(pilot, tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    pilot.answer = _document({"id": "write", "tool": "set_volume", "args": {"level": 42}})
    original = desktop_plan.VolumeSuccessContract
    observed = []

    def change_reviewed_condition(expected):
        return original(expected + bool(observed))

    def confirm(_preview):
        observed.append("reviewed")
        return True

    monkeypatch.setattr(desktop_plan, "VolumeSuccessContract", change_reviewed_condition)
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, confirm=confirm)

    assert len(prompts) == 1 and observed == ["reviewed"]
    assert "System volume: blocked." in reply


@pytest.mark.parametrize("reason", ["declined", "permission withdrawn", "unsupported"])
def test_core_volume_dispatch_requires_current_windows_approval(
    pilot, tmp_path, monkeypatch, reason
):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", reason != "unsupported")
    pilot.answer = _document({"id": "write", "tool": "set_volume", "args": {"level": 42}})

    def confirm(_preview):
        if reason == "permission withdrawn":
            pilot.permissions.clear()
            return True
        return False

    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, confirm=confirm)

    assert "verified at" not in reply
    assert len(prompts) == (0 if reason == "unsupported" else 1)


def test_core_volume_rechecks_permission_after_consuming_approval(pilot, tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    pilot.answer = _document({"id": "write", "tool": "set_volume", "args": {"level": 42}})
    consume = PlanApprovalLedger.consume
    consumed = []

    def revoke_after_consumption(ledger, approval, binding):
        result = consume(ledger, approval, binding)
        consumed.append(approval)
        pilot.permissions.clear()
        return result

    monkeypatch.setattr(PlanApprovalLedger, "consume", revoke_after_consumption)
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch)

    assert len(prompts) == len(consumed) == 1
    assert reply == "Computer diagnostics are no longer authorized."


@pytest.mark.parametrize("source", [TurnSource.MOBILE, TurnSource.VOICE, TurnSource.CLI])
def test_core_runner_requires_a_desktop_context(pilot, tmp_path, monkeypatch, source):
    with pytest.raises(PermissionError):
        _core_run(pilot, tmp_path, monkeypatch, context=_core_context(source))
    assert not pilot.calls and not pilot.reads


def test_core_runner_stops_when_the_visit_ends_during_planning(pilot, tmp_path, monkeypatch):
    def end_visit():
        pilot.epoch = "visit-b"

    pilot.on_generate = end_visit

    with pytest.raises(TurnCancelledError):
        _core_run(pilot, tmp_path, monkeypatch)
    assert pilot.reads == []


def test_core_runner_respects_the_off_switch(pilot, tmp_path, monkeypatch):
    pilot.settings.typed_plans_enabled = False

    reply, _ = _core_run(pilot, tmp_path, monkeypatch)

    assert reply == "Typed plans are turned off." and not pilot.calls


def test_plan_history_reads_verified_and_interrupted_outcomes_without_dispatch(
    pilot, tmp_path, monkeypatch
):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    monkeypatch.setattr(windows_settings, "_IS_WINDOWS", True)
    pilot.answer = _document({"id": "write", "tool": "set_volume", "args": {"level": 42}})
    provider_calls = []

    def provider(script, **_kwargs):
        provider_calls.append(script)
        return "42"

    monkeypatch.setattr(windows_settings, "_run_ps", provider)
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch)
    assert "System volume verified at 42%." in reply
    assert len(prompts) == 1
    path = tmp_path / "users" / "owner" / "plans" / "journal.sqlite3"

    with closing(sqlite3.connect(path)) as db, db:
        for reference, owner, version, phase, state, timestamp in (
            ("interrupted", "owner", JOURNAL_SCHEMA_VERSION, "dispatching", None, 2_000_000_000),
            ("other", "other-owner", JOURNAL_SCHEMA_VERSION, "settled", "failed", 2_010_000_000),
            ("legacy", "owner", 2, "settled", "failed", 2_020_000_000),
        ):
            db.execute(
                "INSERT INTO plans VALUES (?, ?, 'digest', ?, ?, 'private objective')",
                (reference, owner, version, timestamp),
            )
            db.execute(
                "INSERT INTO steps VALUES (?, 'private step', ?, ?, 0, 'digest',"
                " 'private output', 'private detail', ?)",
                (reference, phase, state, timestamp),
            )
    before = path.read_bytes()
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, objective="history")

    assert len(pilot.calls) == 1 and len(provider_calls) == 2 and not prompts
    assert path.read_bytes() == before
    lines = reply.splitlines()
    assert len(lines) == 4
    assert lines[1].endswith(" | attempted unverified")
    assert lines[2].endswith(" | verified")
    assert lines[-1] == "Check the device state before requesting another change."
    assert all(value not in reply for value in ("private", "other-owner", "42%"))


def test_desktop_resumes_a_recent_plan_with_fresh_exact_review_and_no_model(
    pilot, tmp_path, monkeypatch
):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    monkeypatch.setattr(windows_settings, "_IS_WINDOWS", True)
    pilot.answer = _document(
        {"id": "cpu", "tool": "get_cpu_usage"},
        {
            "id": "volume",
            "tool": "set_volume",
            "requires": [{"ref": "cpu.output.usage_percent", "op": "equals", "value": 42}],
            "args": {"level": {"$ref": "cpu.output.usage_percent"}},
        },
    )
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch)
    assert "System volume: blocked." in reply and not prompts
    history, _ = _core_run(pilot, tmp_path, monkeypatch, objective="history")
    reference = history.splitlines()[1].split(" | ")[1].removeprefix("Plan ")
    pilot.settings.llm_routing_mode = "cloud_only"
    pilot.cpu = 42
    effects = []

    def provider(script, **_kwargs):
        effects.append("set" if ".SetMasterVolumeLevelScalar(" in script else "read")
        return "42"

    monkeypatch.setattr(windows_settings, "_run_ps", provider)
    for expected, count in (("System volume verified at 42%.", 1), ("System volume: verified.", 0)):
        reply, prompts = _core_run(pilot, tmp_path, monkeypatch, objective=f"resume {reference}")
        assert "Rechecked the remaining plan using current observations." in reply
        assert expected in reply
        assert len(prompts) == count
        if prompts:
            assert json.loads(prompts[0])["arguments"] == {"level": 42}
    assert len(pilot.calls) == 1 and effects == ["set", "read"]
    assert "private detail" not in reply and "untrusted restatement" not in reply
    pilot.cpu = 12.5
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, objective=f"resume {reference}")
    assert "System volume: blocked." in reply
    assert "An earlier system volume change was verified." in reply
    assert not prompts and len(pilot.calls) == 1 and effects == ["set", "read"]


def test_desktop_recovery_refuses_missing_or_other_owner_reference_without_model_or_storage(
    pilot, tmp_path, monkeypatch
):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    _core_run(pilot, tmp_path, monkeypatch)
    history, _ = _core_run(pilot, tmp_path, monkeypatch, objective="history")
    reference = history.splitlines()[1].split(" | ")[1].removeprefix("Plan ")
    other_context = replace(_core_context(), user_id="other-owner")

    reply, prompts = _core_run(
        pilot, tmp_path, monkeypatch, objective=f"resume {reference}", context=other_context
    )
    assert reply == "Use /plan history and copy a current reference into /plan resume."
    assert not prompts and len(pilot.calls) == 1 and pilot.reads == ["cpu", "memory"]
    assert not (tmp_path / "users" / "other-owner").exists()

    pilot.permissions.clear()
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, objective=f"resume {reference}")
    assert reply == "Plan recovery is no longer authorized." and not prompts


def test_plan_history_requires_a_current_owner_and_leaves_missing_storage_uncreated(
    pilot, tmp_path, monkeypatch
):
    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    pilot.settings.llm_routing_mode = "cloud_only"
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, objective="history")
    assert reply == "There are no recorded desktop plan steps yet."
    assert not prompts and not pilot.calls and not (tmp_path / "users").exists()

    pilot.permissions.clear()
    reply, _ = _core_run(pilot, tmp_path, monkeypatch, objective="history")
    assert reply == "Plan history is no longer authorized."
    assert not (tmp_path / "users").exists()

    pilot.epoch = "visit-b"
    with pytest.raises(TurnCancelledError, match="desktop_visit_ended"):
        _core_run(pilot, tmp_path, monkeypatch, objective="history")


def test_plan_history_withholds_records_when_access_changes_after_the_read(
    pilot, tmp_path, monkeypatch
):
    from rex.actions import plan_journal
    from rex.actions.typed_plan import StepStatus

    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)

    def read(owner, require_access):
        assert owner == "owner"
        require_access()
        pilot.permissions.clear()
        return (plan_journal.RecordedPlanOutcome("private-ref", 0, StepStatus.VERIFIED),)

    monkeypatch.setattr(plan_journal, "recent_plan_outcomes", read)
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, objective="history")
    assert reply == "Plan history is no longer authorized."
    assert not prompts and not pilot.calls


def test_plan_history_refuses_redirected_storage(pilot, tmp_path, monkeypatch):
    from rex.actions import plan_journal

    monkeypatch.setattr(desktop_plan, "_WINDOWS", True)
    monkeypatch.setattr(plan_journal, "is_redirected_path", lambda path: path.name == "owner")

    def unexpected_open(*args, **kwargs):
        pytest.fail("Redirected plan storage was opened")

    monkeypatch.setattr(plan_journal.sqlite3, "connect", unexpected_open)
    reply, prompts = _core_run(pilot, tmp_path, monkeypatch, objective="history")
    assert reply == "Recorded plan outcomes are temporarily unavailable."
    assert not prompts and not pilot.calls
