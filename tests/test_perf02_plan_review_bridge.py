"""PERF-02 bridge from a worker-thread plan review to the resident channel's single round.

Evidence class: local_automated with deterministic_mock models and a scripted
owner answer in place of the signed desktop frame exchange.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rex.actions.plan_approvals import PlanApprovalLedger, owner_review_resolver
from rex.actions.typed_plan import TYPED_PLAN_SCHEMA, StepStatus
from rex.actions.typed_plan_service import run_typed_plan
from rex.background.plan_review import PLAN_REVIEW_TIMEOUT, SingleRoundReview
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry

OWNER = "owner_a"


@pytest.fixture(autouse=True)
def _quiet_audit(monkeypatch):
    monkeypatch.setattr(
        "rex.tools.execution.get_audit_logger",
        lambda: SimpleNamespace(log=lambda _entry: None),
    )


def _exchange(answer: object, seen: list[str], *, delay: float = 0.0, error: bool = False):
    async def exchange(preview: str) -> object:
        seen.append(preview)
        if delay:
            await asyncio.sleep(delay)
        if error:
            raise ConnectionError("desktop closed")
        return answer

    return exchange


def test_one_round_returns_only_an_explicit_true() -> None:
    async def scenario() -> list[Any]:
        loop = asyncio.get_running_loop()
        results = []
        for answer in (True, False, None, "yes", 1):
            seen: list[str] = []
            review = SingleRoundReview(loop, _exchange(answer, seen))
            results.append((await asyncio.to_thread(review.confirm, "p"), seen, review.used))
        return results

    results = asyncio.run(scenario())
    assert [result for result, _, _ in results] == [True, False, False, False, False]
    assert all(seen == ["p"] and used for _, seen, used in results)


def test_second_review_in_one_connection_is_refused_without_prompting() -> None:
    async def scenario() -> tuple[bool, bool, list[str]]:
        seen: list[str] = []
        review = SingleRoundReview(asyncio.get_running_loop(), _exchange(True, seen))
        first = await asyncio.to_thread(review.confirm, "first")
        second = await asyncio.to_thread(review.confirm, "second")
        return first, second, seen

    assert asyncio.run(scenario()) == (True, False, ["first"])


@pytest.mark.parametrize("failure", ["timeout", "error"])
def test_timeout_or_channel_error_is_no(failure: str) -> None:
    async def scenario() -> tuple[bool, list[str]]:
        seen: list[str] = []
        exchange = (
            _exchange(True, seen, delay=5.0)
            if failure == "timeout"
            else _exchange(True, seen, error=True)
        )
        review = SingleRoundReview(asyncio.get_running_loop(), exchange, timeout=0.2)
        return await asyncio.to_thread(review.confirm, "p"), seen

    result, seen = asyncio.run(scenario())
    assert result is False and seen == ["p"]


def test_review_on_the_event_loop_thread_is_refused() -> None:
    async def scenario() -> tuple[bool, list[str]]:
        seen: list[str] = []
        review = SingleRoundReview(asyncio.get_running_loop(), _exchange(True, seen))
        return review.confirm("p"), seen

    assert asyncio.run(scenario()) == (False, [])


def test_closed_loop_and_bounds_are_refused() -> None:
    loop = asyncio.new_event_loop()
    loop.close()
    assert SingleRoundReview(loop, _exchange(True, [])).confirm("p") is False
    for timeout in (0, PLAN_REVIEW_TIMEOUT + 1):
        with pytest.raises(ValueError):
            SingleRoundReview(loop, _exchange(True, []), timeout=timeout)


def test_plan_in_a_worker_gets_one_exact_approval_per_connection(tmp_path: Path) -> None:
    unlocked: list[str] = []
    registry = ToolRegistry()
    registry.register(
        Tool(
            "unlock",
            "Unlock a door",
            ["home"],
            [],
            lambda door: unlocked.append(door) or {"door": door},
            operation="mutation",
            risk="sensitive",
            verifier=lambda args, _output: args["door"] in unlocked,
        )
    )
    ledger = PlanApprovalLedger(tmp_path / "approvals.sqlite3", owner_user_id=OWNER)
    document = {
        "schema": TYPED_PLAN_SCHEMA,
        "objective": "Unlock two doors",
        "steps": [
            {"id": "front", "tool": "unlock", "args": {"door": "front"}},
            {"id": "back", "tool": "unlock", "args": {"door": "back"}, "after": ["front"]},
        ],
    }

    async def scenario() -> tuple[Any, list[str]]:
        seen: list[str] = []
        review = SingleRoundReview(asyncio.get_running_loop(), _exchange(True, seen))
        resolver = owner_review_resolver(
            ledger, owner_user_id=OWNER, confirm=review.confirm, is_current=lambda: True
        )
        run = await asyncio.to_thread(
            run_typed_plan,
            "Unlock both doors",
            user_id=OWNER,
            settings=SimpleNamespace(typed_plans_enabled=True),
            registry=registry,
            dispatcher=ToolDispatcher(registry),
            generate=lambda _prompt: json.dumps(document),
            plan_id=f"perf02-bridge-{os.getpid()}",
            approvals=ledger,
            approval_resolver=resolver,
        )
        return run, seen

    run, seen = asyncio.run(scenario())
    statuses = {step.step_id: step.status for step in run.result.steps}
    assert statuses == {"front": StepStatus.VERIFIED, "back": StepStatus.BLOCKED}
    assert unlocked == ["front"]
    assert [json.loads(preview)["arguments"] for preview in seen] == [{"door": "front"}]
