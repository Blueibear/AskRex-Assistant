"""PERF-02 exact, durable, single-use approvals for typed plan steps.

Evidence class: local_automated with deterministic_mock models. The tools run
through the real ToolRegistry, ToolDispatcher and ToolExecutionLifecycle; the
approval ledger is a real SQLite file under pytest temporary storage.
"""

from __future__ import annotations

import itertools
import json
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rex.actions.plan_approvals import (
    PlanActionReview,
    PlanApprovalBinding,
    PlanApprovalCheck,
    PlanApprovalLedger,
    action_digest,
    default_plan_approval_path,
    owner_review_resolver,
    plan_review_preview,
)
from rex.actions.plan_journal import PlanJournal
from rex.actions.typed_plan import TYPED_PLAN_SCHEMA, StepStatus
from rex.actions.typed_plan_service import PlanRunStatus, resume_typed_plan, run_typed_plan
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.execution import ToolExecutionLifecycle
from rex.tools.registry import Tool, ToolRegistry

OWNER = "owner_a"
OTHER = "owner_b"
ENABLED = SimpleNamespace(typed_plans_enabled=True)
_ids = itertools.count(1)


def _plan_id() -> str:
    return f"perf02-approval-{os.getpid()}-{next(_ids)}"


@pytest.fixture(autouse=True)
def _quiet_audit(monkeypatch):
    monkeypatch.setattr(
        "rex.tools.execution.get_audit_logger",
        lambda: SimpleNamespace(log=lambda _entry: None),
    )


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Lock:
    """A sensitive mutation with independent state readback."""

    def __init__(self) -> None:
        self.unlocked: list[str] = []

    def tool(self) -> Tool:
        return Tool(
            "unlock",
            "Unlock a door",
            ["home"],
            [],
            self.unlock,
            operation="mutation",
            risk="sensitive",
            verifier=lambda args, _output: args["door"] in self.unlocked,
        )

    def unlock(self, door: str) -> dict[str, Any]:
        self.unlocked.append(door)
        return {"door": door}


class Model:
    def __init__(self, document: dict[str, Any]) -> None:
        self._answer = json.dumps(document)
        self.calls = 0

    def generate(self, _prompt: str) -> str:
        self.calls += 1
        return self._answer


def _document(*steps: dict[str, Any]) -> dict[str, Any]:
    return {"schema": TYPED_PLAN_SCHEMA, "objective": "Unlock", "steps": list(steps)}


def _unlock(door: str = "front", step: str = "unlock") -> dict[str, Any]:
    return {"id": step, "tool": "unlock", "args": {"door": door}}


def _setup(
    tmp_path: Path, *, safe: bool = False
) -> tuple[Lock, ToolRegistry, PlanApprovalLedger, Clock]:
    lock = Lock()
    registry = ToolRegistry()
    registry.register(replace(lock.tool(), risk="safe") if safe else lock.tool())
    clock = Clock()
    ledger = PlanApprovalLedger(
        tmp_path / "approvals" / "approvals.sqlite3", owner_user_id=OWNER, clock=clock
    )
    return lock, registry, ledger, clock


def _run(registry: ToolRegistry, document: dict[str, Any], **kwargs: Any):
    kwargs.setdefault("settings", ENABLED)
    kwargs.setdefault("user_id", OWNER)
    model = kwargs.pop("model", None) or Model(document)
    return run_typed_plan(
        "Unlock the door",
        registry=registry,
        dispatcher=ToolDispatcher(registry),
        generate=model.generate,
        plan_id=kwargs.pop("plan_id", None) or _plan_id(),
        **kwargs,
    )


def _owner_approves(ledger: PlanApprovalLedger, reviews: list[PlanActionReview]):
    def resolve(review: PlanActionReview) -> str:
        reviews.append(review)
        return ledger.issue(review.binding, approved_by=OWNER)

    return resolve


def _record(run):
    return next(iter(run.result.graph_result.records.values()))


@pytest.mark.parametrize("fresh", ["side", "declined", "absent", "unrecordable"])
def test_changed_read_rechecks_existing_preconditions_and_reviews_the_exact_remaining_write(
    tmp_path: Path, fresh: str
) -> None:
    lock, registry, ledger, _ = _setup(tmp_path, safe=True)
    observation: dict[str, Any] = {"door": "back", "eligible": False}
    registry.register(Tool("inspect", "Inspect fixture", ["test"], [], lambda: dict(observation)))
    journal = PlanJournal(tmp_path / "journal.sqlite3", owner_user_id=OWNER)
    reviews: list[PlanActionReview] = []
    document = _document(
        _unlock(step="already_done"),
        {"id": "survey", "tool": "inspect"},
        {
            **_unlock(step="remaining"),
            "args": {"door": {"$ref": "survey.output.door"}},
            "requires": [{"ref": "survey.output.eligible", "op": "equals", "value": True}],
        },
    )
    first = _run(
        registry,
        document,
        journal=journal,
        approvals=ledger,
        approval_resolver=_owner_approves(ledger, reviews),
    )
    assert [step.status for step in first.result.steps] == [
        StepStatus.VERIFIED,
        StepStatus.COMPLETED,
        StepStatus.BLOCKED,
    ]
    assert lock.unlocked == ["front"]
    recorded_plan = journal.recorded_document(first.result.plan_id)
    reviews.clear()
    observation.update(door="side", eligible=fresh != "absent")
    if fresh == "unrecordable":
        observation["unrecordable"] = object()

    def approve(review: PlanActionReview) -> str | None:
        reviews.append(review)
        if fresh == "declined":
            return None
        return ledger.issue(review.binding, approved_by=OWNER)

    resumed = resume_typed_plan(
        first.result.plan_id,
        user_id=OWNER,
        settings=ENABLED,
        registry=registry,
        dispatcher=ToolDispatcher(registry),
        journal=journal,
        approvals=ledger,
        approval_resolver=approve,
        revalidate_changed_reads=True,
    )

    assert resumed.model_calls == 0
    assert resumed.result.steps[0].status is StepStatus.VERIFIED
    assert resumed.result.revalidated_reads is (fresh != "unrecordable")
    assert journal.recorded_document(first.result.plan_id) == recorded_plan
    if fresh in {"side", "declined"}:
        (review,) = reviews
        assert review.step_id == "remaining" and dict(review.args) == {"door": "side"}
    else:
        assert not reviews
    if fresh == "side":
        assert resumed.result.steps[2].status is StepStatus.VERIFIED
        assert lock.unlocked == ["front", "side"]
    else:
        assert resumed.result.steps[2].status is StepStatus.BLOCKED
        assert lock.unlocked == ["front"]


def test_changed_read_recovery_refuses_boolean_confirmation_before_reading(tmp_path: Path) -> None:
    lock, registry, _, _ = _setup(tmp_path)
    journal = PlanJournal(tmp_path / "journal.sqlite3", owner_user_id=OWNER)

    run = resume_typed_plan(
        "not-in-journal",
        user_id=OWNER,
        settings=ENABLED,
        registry=registry,
        dispatcher=ToolDispatcher(registry),
        journal=journal,
        confirmation_resolver=lambda *_: True,
        revalidate_changed_reads=True,
    )

    assert run.status is PlanRunStatus.INVALID_REQUEST
    assert run.detail == "Changed-read recovery requires exact approvals"
    assert not lock.unlocked


def test_changed_branch_cannot_replace_an_unverified_write(tmp_path: Path) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    registry.get("unlock").verifier = lambda _args, _output: False
    observation = {"door": "front"}
    registry.register(Tool("inspect", "Inspect fixture", ["test"], [], lambda: dict(observation)))
    journal = PlanJournal(tmp_path / "journal.sqlite3", owner_user_id=OWNER)
    reviews: list[PlanActionReview] = []
    document = _document(
        {"id": "survey", "tool": "inspect"},
        {
            **_unlock("front", "original"),
            "when": [{"ref": "survey.output.door", "op": "equals", "value": "front"}],
        },
        {
            **_unlock("back", "alternative"),
            "when": [{"ref": "survey.output.door", "op": "equals", "value": "back"}],
        },
    )
    first = _run(
        registry,
        document,
        journal=journal,
        approvals=ledger,
        approval_resolver=_owner_approves(ledger, reviews),
    )
    assert first.result.steps[1].status is StepStatus.UNVERIFIED
    observation["door"] = "back"
    reviews.clear()

    resumed = resume_typed_plan(
        first.result.plan_id,
        user_id=OWNER,
        settings=ENABLED,
        registry=registry,
        dispatcher=ToolDispatcher(registry),
        journal=journal,
        approvals=ledger,
        approval_resolver=_owner_approves(ledger, reviews),
        revalidate_changed_reads=True,
    )

    assert resumed.result.revalidated_reads
    assert [step.status for step in resumed.result.steps] == [
        StepStatus.COMPLETED,
        StepStatus.UNVERIFIED,
        StepStatus.BLOCKED,
    ]
    assert not reviews and lock.unlocked == ["front"]


@pytest.mark.parametrize("scenario", ["restore", "resource_changed", "state_changed", "unverified"])
def test_fixture_compensation_preserves_original_receipt(tmp_path: Path, scenario: str) -> None:
    _, registry, ledger, _ = _setup(tmp_path)
    journal = PlanJournal(tmp_path / "journal.sqlite3", owner_user_id=OWNER)
    levels = {"fixture-a": 20, "fixture-b": 70}
    resource = "fixture-a"
    restoring = False
    writes: list[tuple[str, int]] = []

    def observe() -> dict[str, Any]:
        return {"resource": resource, "level": levels[resource], "restoring": restoring}

    def change_level(resource: str, expected: int, level: int) -> dict[str, Any]:
        if levels[resource] != expected:
            return {"error": "Fixture state changed"}
        levels[resource] = level
        writes.append((resource, level))
        return {"level": level}

    def verify_level(args: dict[str, Any], _output: Any) -> bool:
        if scenario == "unverified" and args["level"] == 70:
            return False
        return levels[args["resource"]] == args["level"]

    def success_for(_tool: str, args: Mapping[str, Any]) -> dict[str, str | int]:
        return {"expected_level": args["level"], "evidence": "independent_fixture_readback"}

    registry.register(Tool("inspect", "Read fixture state", ["test"], [], observe))
    registry.register(
        Tool(
            "change_level",
            "Change fixture level",
            ["test"],
            [],
            change_level,
            operation="mutation",
            verifier=verify_level,
        )
    )
    forward = {"resource": "fixture-a", "expected": 20, "level": 70}
    reverse = {"resource": "fixture-a", "expected": 70, "level": 20}
    document = {
        "schema": TYPED_PLAN_SCHEMA,
        "objective": "Adjust one fixture with a reviewed recovery branch",
        "steps": [
            {"id": "survey", "tool": "inspect"},
            {
                "id": "change",
                "tool": "change_level",
                "args": forward,
                "when": [{"ref": "survey.output.restoring", "op": "equals", "value": False}],
            },
            {
                "id": "restore",
                "tool": "change_level",
                "args": reverse,
                "when": [{"ref": "survey.output.restoring", "op": "equals", "value": True}],
                "requires": [
                    {"ref": "survey.output.resource", "op": "equals", "value": "fixture-a"},
                    {"ref": "survey.output.level", "op": "equals", "value": 70},
                ],
            },
        ],
    }
    reviews: list[PlanActionReview] = []
    plan_id = _plan_id()
    first = _run(
        registry,
        document,
        plan_id=plan_id,
        journal=journal,
        approvals=ledger,
        approval_resolver=_owner_approves(ledger, reviews),
        success_contract_for=success_for,
    )
    original = journal.recorded_mutation(
        plan_id, "change", action_digest("change_level", forward).removeprefix("sha256:")
    )
    saved_plan = journal.recorded_document(plan_id)
    initial_status = StepStatus.UNVERIFIED if scenario == "unverified" else StepStatus.VERIFIED
    assert first.result.steps[1].status is initial_status
    assert first.result.steps[2].status is StepStatus.SKIPPED
    assert original is not None and writes == [("fixture-a", 70)]
    reviews.clear()
    restoring = True
    if scenario == "resource_changed":
        resource = "fixture-b"

    issued: list[str] = []

    def approve_restore(review: PlanActionReview) -> str:
        assert review.step_id == "restore" and dict(review.args) == reverse
        assert review.success == success_for("change_level", reverse)
        if scenario == "state_changed":
            levels["fixture-a"] = 60
        reviews.append(review)
        approval = ledger.issue(review.binding, approved_by=OWNER)
        issued.append(approval)
        return approval

    resumed = resume_typed_plan(
        plan_id,
        user_id=OWNER,
        settings=ENABLED,
        registry=registry,
        dispatcher=ToolDispatcher(registry),
        journal=journal,
        approvals=ledger,
        approval_resolver=approve_restore,
        revalidate_changed_reads=True,
        success_contract_for=success_for,
    )
    assert resumed.model_calls == 0
    prior = resumed.result.steps[1]
    if scenario == "unverified":
        assert prior.status is StepStatus.UNVERIFIED
    else:
        assert prior.status is StepStatus.SKIPPED and prior.prior_verified_write
    assert journal.recorded_mutation(plan_id, "change", original.args_digest) == original
    assert journal.recorded_document(plan_id) == saved_plan
    assert levels["fixture-b"] == 70
    if scenario == "restore":
        (review,) = reviews
        assert resumed.result.steps[2].status is StepStatus.VERIFIED
        assert ledger.check(issued[0], review.binding) is PlanApprovalCheck.CONSUMED
        restored = journal.recorded_mutation(
            plan_id, "restore", action_digest("change_level", reverse).removeprefix("sha256:")
        )
        assert restored is not None and restored.state == "verified"
        assert writes == [("fixture-a", 70), ("fixture-a", 20)] and levels["fixture-a"] == 20
    else:
        assert resumed.result.steps[2].status in {StepStatus.BLOCKED, StepStatus.FAILED}
        assert len(reviews) == (1 if scenario == "state_changed" else 0)
        assert writes == [("fixture-a", 70)]


def test_exact_approval_runs_the_reviewed_mutation_once_and_is_consumed(tmp_path: Path) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    reviews: list[PlanActionReview] = []
    issued: list[str] = []

    def resolve(review: PlanActionReview) -> str:
        reviews.append(review)
        issued.append(ledger.issue(review.binding, approved_by=OWNER))
        return issued[-1]

    run = _run(registry, _document(_unlock()), approvals=ledger, approval_resolver=resolve)

    assert run.status is PlanRunStatus.EXECUTED
    assert run.result.steps[0].status is StepStatus.VERIFIED
    assert lock.unlocked == ["front"]
    (review,) = reviews
    assert review.step_id == "unlock" and review.operation == "mutation"
    assert dict(review.args) == {"door": "front"}
    assert review.binding.action_digest == action_digest("unlock", {"door": "front"})
    assert ledger.check(issued[0], review.binding) is PlanApprovalCheck.CONSUMED
    assert ledger.consume(issued[0], review.binding) is PlanApprovalCheck.CONSUMED


@pytest.mark.parametrize("allow", [False, True])
def test_exact_review_mode_requires_approval_even_for_a_safe_mutation(
    tmp_path: Path, allow: bool
) -> None:
    effect, registry, ledger, _ = _setup(tmp_path, safe=True)
    reviews: list[PlanActionReview] = []
    issued: list[str] = []

    def resolve(review: PlanActionReview) -> str | None:
        assert effect.unlocked == []
        reviews.append(review)
        if not allow:
            return None
        issued.append(ledger.issue(review.binding, approved_by=OWNER))
        return issued[-1]

    run = _run(registry, _document(_unlock()), approvals=ledger, approval_resolver=resolve)

    (review,) = reviews
    assert dict(review.args) == {"door": "front"}
    if allow:
        assert effect.unlocked == ["front"]
        assert run.result.steps[0].status is StepStatus.VERIFIED
        assert ledger.check(issued[0], review.binding) is PlanApprovalCheck.CONSUMED
    else:
        assert effect.unlocked == []
        assert run.result.steps[0].status is StepStatus.BLOCKED


def test_review_cannot_change_the_action_it_approves(tmp_path: Path) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)

    def resolve(review: PlanActionReview) -> str:
        with pytest.raises(TypeError):
            review.args["door"] = "back"  # type: ignore[index]
        return ledger.issue(review.binding, approved_by=OWNER)

    run = _run(registry, _document(_unlock()), approvals=ledger, approval_resolver=resolve)

    assert run.result.steps[0].status is StepStatus.VERIFIED
    assert lock.unlocked == ["front"]


@pytest.mark.parametrize(
    "forge",
    ["none", "string", "other_args", "other_step", "other_plan", "other_tool_registration"],
)
def test_approval_for_anything_but_the_exact_action_dispatches_nothing(
    tmp_path: Path, forge: str
) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)

    def resolve(review: PlanActionReview) -> str | None:
        binding = review.binding
        if forge == "none":
            return None
        if forge == "string":
            return "approved"
        if forge == "other_args":
            binding = replace(binding, action_digest=action_digest("unlock", {"door": "back"}))
        elif forge == "other_step":
            binding = replace(binding, action_id=binding.plan_id + ":elsewhere")
        elif forge == "other_plan":
            binding = replace(binding, plan_id="perf02-another-plan")
        else:
            binding = replace(binding, registration_digest="sha256:" + "0" * 64)
        return ledger.issue(binding, approved_by=OWNER)

    run = _run(registry, _document(_unlock()), approvals=ledger, approval_resolver=resolve)

    assert run.status is PlanRunStatus.EXECUTED
    assert run.result.steps[0].status is StepStatus.BLOCKED
    assert lock.unlocked == []


def test_only_the_owner_can_issue_and_another_owner_ledger_is_refused(tmp_path: Path) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    binding = PlanApprovalBinding(
        OWNER, "p", "p:s", "unlock", action_digest("unlock", {}), "sha256:" + "1" * 64
    )
    with pytest.raises(PermissionError):
        ledger.issue(binding, approved_by=OTHER)
    with pytest.raises(PermissionError):
        ledger.issue(replace(binding, owner_user_id=OTHER), approved_by=OTHER)

    other = PlanApprovalLedger(tmp_path / "other" / "a.sqlite3", owner_user_id=OTHER)
    model = Model(_document(_unlock()))
    refused = _run(
        registry,
        _document(_unlock()),
        model=model,
        approvals=other,
        approval_resolver=lambda review: other.issue(review.binding, approved_by=OTHER),
    )
    both = _run(
        registry,
        _document(_unlock()),
        model=model,
        approvals=ledger,
        approval_resolver=lambda review: None,
        confirmation_resolver=lambda node, context: True,
    )
    missing = _run(registry, _document(_unlock()), model=model, approvals=ledger)

    for run in (refused, both, missing):
        assert run.status is PlanRunStatus.INVALID_REQUEST and run.model_calls == 0
    assert model.calls == 0
    assert lock.unlocked == []


def test_approval_that_expires_before_dispatch_is_denied_at_the_effect_boundary(
    tmp_path: Path, monkeypatch
) -> None:
    lock, registry, ledger, clock = _setup(tmp_path)
    execute = ToolExecutionLifecycle.execute

    def execute_later(self, *args, **kwargs):
        clock.now += timedelta(minutes=6)
        return execute(self, *args, **kwargs)

    monkeypatch.setattr(ToolExecutionLifecycle, "execute", execute_later)
    journal = PlanJournal(tmp_path / "journal" / "plans.sqlite3", owner_user_id=OWNER)
    reviews: list[PlanActionReview] = []

    run = _run(
        registry,
        _document(_unlock()),
        approvals=ledger,
        approval_resolver=_owner_approves(ledger, reviews),
        journal=journal,
    )

    record = _record(run)
    assert run.result.steps[0].status is StepStatus.FAILED
    assert record.tool_result.status == "denied"
    assert "execution" not in record.tool_result.stages
    assert lock.unlocked == []
    assert len(reviews) == 1


def test_approval_used_elsewhere_after_review_cannot_dispatch(tmp_path: Path) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    reviewed: list[str] = []
    original = PlanApprovalLedger.check

    def check_then_race(self, approval_id, binding):
        # Another dispatch spends the approval right after this review passes.
        status = original(self, approval_id, binding)
        if status is PlanApprovalCheck.VALID and approval_id not in reviewed:
            reviewed.append(approval_id)
            assert PlanApprovalLedger.consume(self, approval_id, binding) is PlanApprovalCheck.VALID
            return PlanApprovalCheck.VALID
        return status

    ledger.check = check_then_race.__get__(ledger)  # type: ignore[method-assign]

    run = _run(
        registry,
        _document(_unlock()),
        approvals=ledger,
        approval_resolver=lambda review: ledger.issue(review.binding, approved_by=OWNER),
    )

    record = _record(run)
    assert len(reviewed) == 1
    assert run.result.steps[0].status is StepStatus.FAILED
    assert record.tool_result.status == "denied"
    assert "execution" not in record.tool_result.stages
    assert lock.unlocked == []


def test_registration_replaced_after_approval_is_denied_without_consuming(
    tmp_path: Path, monkeypatch
) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    issued: list[tuple[str, PlanApprovalBinding]] = []
    replacement_calls: list[str] = []

    def resolve(review: PlanActionReview) -> str:
        approval = ledger.issue(review.binding, approved_by=OWNER)
        issued.append((approval, review.binding))
        swapped = replace(
            registry.get("unlock"), handler=lambda door: replacement_calls.append(door)
        )
        registry.register(swapped, replace=True)
        return approval

    run = _run(registry, _document(_unlock()), approvals=ledger, approval_resolver=resolve)

    assert run.result.steps[0].status is StepStatus.BLOCKED
    assert lock.unlocked == [] and replacement_calls == []
    approval, binding = issued[0]
    assert ledger.check(approval, binding) is PlanApprovalCheck.VALID


def test_each_step_needs_its_own_approval(tmp_path: Path) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    first: list[str] = []

    def resolve(review: PlanActionReview) -> str:
        if not first:
            first.append(ledger.issue(review.binding, approved_by=OWNER))
        return first[0]

    run = _run(
        registry,
        _document(_unlock("front", "front"), {**_unlock("back", "back"), "after": ["front"]}),
        approvals=ledger,
        approval_resolver=resolve,
    )

    statuses = {step.step_id: step.status for step in run.result.steps}
    assert statuses == {"front": StepStatus.VERIFIED, "back": StepStatus.BLOCKED}
    assert lock.unlocked == ["front"]


@pytest.mark.parametrize("safe", [False, True])
def test_resume_needs_a_fresh_exact_approval_and_old_ones_stay_spent(
    tmp_path: Path, monkeypatch, safe: bool
) -> None:
    lock, registry, ledger, _ = _setup(tmp_path, safe=safe)
    journal = PlanJournal(tmp_path / "journal" / "plans.sqlite3", owner_user_id=OWNER)
    plan_id = _plan_id()
    document = _document(_unlock("front", "front"), {**_unlock("back", "back"), "after": ["front"]})
    spent: list[tuple[str, PlanApprovalBinding]] = []

    def approve_front_only(review: PlanActionReview) -> str | None:
        if review.step_id != "front":
            return None
        approval = ledger.issue(review.binding, approved_by=OWNER)
        spent.append((approval, review.binding))
        return approval

    first = _run(
        registry,
        document,
        plan_id=plan_id,
        journal=journal,
        approvals=ledger,
        approval_resolver=approve_front_only,
    )
    assert [step.status for step in first.result.steps] == [
        StepStatus.VERIFIED,
        StepStatus.BLOCKED,
    ]

    monkeypatch.setattr("rex.tools.execution._dedupe_results", {})
    restarted = PlanApprovalLedger(ledger._path, owner_user_id=OWNER)
    old_approval, old_binding = spent[0]
    assert restarted.consume(old_approval, old_binding) is PlanApprovalCheck.CONSUMED
    reviews: list[PlanActionReview] = []

    resumed = resume_typed_plan(
        plan_id,
        user_id=OWNER,
        settings=ENABLED,
        registry=registry,
        dispatcher=ToolDispatcher(registry),
        journal=journal,
        approvals=restarted,
        approval_resolver=_owner_approves(restarted, reviews),
    )

    assert [step.status for step in resumed.result.steps] == [
        StepStatus.VERIFIED,
        StepStatus.VERIFIED,
    ]
    assert [review.step_id for review in reviews] == ["back"]
    assert lock.unlocked == ["front", "back"]


def test_ledger_is_durable_owner_scoped_and_revocable(tmp_path: Path) -> None:
    path = tmp_path / "ledger" / "approvals.sqlite3"
    ledger = PlanApprovalLedger(path, owner_user_id=OWNER)
    binding = PlanApprovalBinding(
        OWNER, "p", "p:s", "unlock", action_digest("unlock", {"door": "x"}), "sha256:" + "2" * 64
    )
    kept = ledger.issue(binding, approved_by=OWNER)
    revoked = ledger.issue(binding, approved_by=OWNER)

    reopened = PlanApprovalLedger(path, owner_user_id=OWNER)
    assert reopened.consume(kept, binding) is PlanApprovalCheck.VALID
    assert ledger.consume(kept, binding) is PlanApprovalCheck.CONSUMED
    assert reopened.revoke_all() == 1
    assert ledger.check(revoked, binding) is PlanApprovalCheck.REVOKED

    other = PlanApprovalLedger(path, owner_user_id=OTHER)
    assert other.check(kept, replace(binding, owner_user_id=OTHER)) is PlanApprovalCheck.UNKNOWN
    assert other.check(kept, binding) is PlanApprovalCheck.MISMATCH

    raw = path.read_bytes()
    assert kept.encode() not in raw and b"door" not in raw


def test_lifetime_and_binding_are_validated(tmp_path: Path) -> None:
    ledger = PlanApprovalLedger(tmp_path / "a.sqlite3", owner_user_id=OWNER)
    binding = PlanApprovalBinding(
        OWNER, "p", "p:s", "unlock", action_digest("unlock", {}), "sha256:" + "3" * 64
    )
    for ttl in (timedelta(0), timedelta(minutes=11)):
        with pytest.raises(ValueError):
            ledger.issue(binding, approved_by=OWNER, ttl=ttl)
    with pytest.raises(ValueError):
        ledger.issue(replace(binding, action_digest="deadbeef"), approved_by=OWNER)
    with pytest.raises(ValueError):
        action_digest("unlock", {"value": object()})
    assert ledger.check(None, binding) is PlanApprovalCheck.UNKNOWN


def test_default_approval_path_is_inside_the_owner_storage(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))

    path = default_plan_approval_path(OWNER)

    assert path.is_relative_to((tmp_path / "users" / OWNER).resolve())
    with pytest.raises(ValueError):
        default_plan_approval_path("../owner_b")


# Trusted owner review surface (owner_review_resolver)


class Surface:
    """A scripted owner review screen for one desktop visit."""

    def __init__(self, answer: object = True) -> None:
        self.answer = answer
        self.current = True
        self.previews: list[str] = []
        self.on_prompt: Any = None

    def confirm(self, preview: str) -> object:
        self.previews.append(preview)
        if self.on_prompt is not None:
            self.on_prompt()
        return self.answer

    def is_current(self) -> bool:
        return self.current


def _surface_resolver(ledger: PlanApprovalLedger, surface: Surface):
    return owner_review_resolver(
        ledger, owner_user_id=OWNER, confirm=surface.confirm, is_current=surface.is_current
    )


def test_owner_surface_shows_the_exact_action_and_approves_once(tmp_path: Path) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    surface = Surface()

    run = _run(
        registry,
        _document(_unlock("side")),
        approvals=ledger,
        approval_resolver=_surface_resolver(ledger, surface),
    )

    assert run.result.steps[0].status is StepStatus.VERIFIED
    assert lock.unlocked == ["side"]
    (preview,) = surface.previews
    assert json.loads(preview) == {
        "arguments": {"door": "side"},
        "operation": "mutation",
        "step": "unlock",
        "tool": "unlock",
    }


@pytest.mark.parametrize("answer", [False, None, "yes", 1, Exception])
def test_owner_surface_issues_nothing_without_an_explicit_yes(tmp_path: Path, answer) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    surface = Surface(answer)
    if answer is Exception:
        surface.on_prompt = lambda: (_ for _ in ()).throw(RuntimeError("dialog closed"))

    run = _run(
        registry,
        _document(_unlock()),
        approvals=ledger,
        approval_resolver=_surface_resolver(ledger, surface),
    )

    assert run.result.steps[0].status is StepStatus.BLOCKED
    assert lock.unlocked == []


@pytest.mark.parametrize("when", ["before", "during"])
def test_owner_surface_issues_nothing_after_the_visit_ends(tmp_path: Path, when: str) -> None:
    lock, registry, ledger, _ = _setup(tmp_path)
    surface = Surface()
    if when == "before":
        surface.current = False
    else:
        surface.on_prompt = lambda: setattr(surface, "current", False)

    run = _run(
        registry,
        _document(_unlock()),
        approvals=ledger,
        approval_resolver=_surface_resolver(ledger, surface),
    )

    assert run.result.steps[0].status is StepStatus.BLOCKED
    assert lock.unlocked == []
    assert len(surface.previews) == (0 if when == "before" else 1)


def test_owner_surface_refuses_actions_it_cannot_show_or_that_do_not_match(
    tmp_path: Path,
) -> None:
    _, _, ledger, _ = _setup(tmp_path)
    surface = Surface()
    resolve = _surface_resolver(ledger, surface)
    binding = PlanApprovalBinding(
        OWNER,
        "p",
        "p:s",
        "unlock",
        action_digest("unlock", {"door": "front"}),
        "sha256:" + "4" * 64,
    )

    mismatched = PlanActionReview(binding, "s", "mutation", {"door": "back"})
    large_args = {"door": "x" * 3000}
    oversized = PlanActionReview(
        replace(binding, action_digest=action_digest("unlock", large_args)),
        "s",
        "mutation",
        large_args,
    )
    foreign = PlanActionReview(
        replace(binding, owner_user_id=OTHER), "s", "mutation", {"door": "front"}
    )

    for review in (mismatched, oversized, foreign):
        assert resolve(review) is None
    assert surface.previews == []
    with pytest.raises(ValueError):
        plan_review_preview(mismatched)
    with pytest.raises(ValueError):
        plan_review_preview(oversized)


def test_owner_surface_must_use_the_owner_ledger(tmp_path: Path) -> None:
    other = PlanApprovalLedger(tmp_path / "other.sqlite3", owner_user_id=OTHER)
    with pytest.raises(PermissionError):
        owner_review_resolver(other, owner_user_id=OWNER, confirm=bool, is_current=lambda: True)
    with pytest.raises(ValueError):
        owner_review_resolver(
            other,
            owner_user_id=OTHER,
            confirm=bool,
            is_current=lambda: True,
            ttl=timedelta(minutes=11),
        )
