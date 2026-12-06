"""PERF-02 resident typed plan channel: real Core server, real desktop client.

Evidence class: local_automated. The assistant's plan runner is a synthetic
stand-in that uses the real owner_review_resolver, SingleRoundReview bridge and
PlanApprovalLedger, so approvals are issued only through the signed review round.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from rex.actions.plan_approvals import (
    PlanActionReview,
    PlanApprovalBinding,
    PlanApprovalCheck,
    PlanApprovalLedger,
    action_digest,
    owner_review_resolver,
)
from rex.background.core_server import CoreServer
from rex.background.desktop_agent import run_resident_typed_plan
from rex.background.paths import BackgroundPaths
from rex.credential_vault import InMemoryCredentialVault
from rex.identity import get_desktop_owner_snapshot, set_session_user

OWNER = "owner"


def _review(step: str, door: str) -> PlanActionReview:
    args = {"door": door}
    binding = PlanApprovalBinding(
        OWNER,
        "plan-1",
        f"plan-1:{step}",
        "unlock",
        action_digest("unlock", args),
        "sha256:" + "6" * 64,
    )
    return PlanActionReview(binding, step, "mutation", args)


class _PlanAssistant:
    """Synthetic plan runner: asks for each step in turn through the real resolver."""

    def __init__(self, ledger: PlanApprovalLedger, steps: list[PlanActionReview]) -> None:
        self.ledger = ledger
        self.steps = steps
        self.issued: list[tuple[str, PlanActionReview]] = []
        self.objectives: list[str] = []

    def run_reviewed_desktop_plan(self, context, *, objective, confirm, is_current_visit):
        assert context.user_id == OWNER
        self.objectives.append(objective)
        resolve = owner_review_resolver(
            self.ledger, owner_user_id=OWNER, confirm=confirm, is_current=is_current_visit
        )
        outcomes = []
        for review in self.steps:
            approval = resolve(review)
            if approval is not None:
                self.issued.append((approval, review))
            outcomes.append(f"{review.step_id}:{'approved' if approval else 'blocked'}")
        return " ".join(outcomes) or "nothing to review"


@pytest.fixture
def owner_session(tmp_path, monkeypatch):
    from rex.background import desktop_agent

    monkeypatch.setattr("rex.identity._session_state_path", lambda: tmp_path / "session.json")
    set_session_user(OWNER)
    vault = InMemoryCredentialVault()
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)
    selected = get_desktop_owner_snapshot()
    assert selected is not None
    return selected[1]


def _run(tmp_path: Path, assistant, confirm, objective: str = "Unlock the doors") -> str:
    selected = get_desktop_owner_snapshot()
    assert selected is not None

    async def scenario() -> str:
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        server = CoreServer(
            assistant_factory=lambda: assistant, paths=paths, serve_desktop_agents=True
        )
        await server.start()
        try:
            return await run_resident_typed_plan(
                paths.state_dir,
                owner=OWNER,
                objective=objective,
                selection_epoch=selected[1],
                confirm=confirm,
            )
        finally:
            await server.close()

    return asyncio.run(scenario())


def _ledger(tmp_path: Path) -> PlanApprovalLedger:
    return PlanApprovalLedger(tmp_path / "approvals" / "a.sqlite3", owner_user_id=OWNER)


def test_owner_yes_issues_one_exact_approval_and_later_steps_stay_blocked(
    tmp_path, owner_session
) -> None:
    ledger = _ledger(tmp_path)
    assistant = _PlanAssistant(ledger, [_review("front", "front"), _review("back", "back")])
    shown: list[str] = []

    async def confirm(preview: str) -> bool:
        shown.append(preview)
        return True

    reply = _run(tmp_path, assistant, confirm)

    assert reply == "front:approved back:blocked"
    assert assistant.objectives == ["Unlock the doors"]
    assert len(shown) == 1 and '"door":"front"' in shown[0]
    ((approval, review),) = assistant.issued
    assert ledger.check(approval, review.binding) is PlanApprovalCheck.VALID


@pytest.mark.parametrize("answer", [False, None, "yes"])
def test_owner_no_issues_nothing_and_returns_cancelled(tmp_path, owner_session, answer) -> None:
    assistant = _PlanAssistant(_ledger(tmp_path), [_review("front", "front")])

    async def confirm(_preview: str):
        return answer

    assert _run(tmp_path, assistant, confirm) == "cancelled"
    assert assistant.issued == []


def test_plan_without_a_review_returns_its_signed_result(tmp_path, owner_session) -> None:
    assistant = _PlanAssistant(_ledger(tmp_path), [])

    async def confirm(_preview: str) -> bool:
        raise AssertionError("no review expected")

    assert _run(tmp_path, assistant, confirm) == "nothing to review"


def test_core_without_a_plan_runner_reports_unavailable(tmp_path, owner_session) -> None:
    class _NoPlans:
        pass

    async def confirm(_preview: str) -> bool:
        return True

    with pytest.raises(PermissionError):
        _run(tmp_path, _NoPlans(), confirm)


def test_owner_change_during_review_issues_nothing(tmp_path, owner_session) -> None:
    assistant = _PlanAssistant(_ledger(tmp_path), [_review("front", "front")])

    async def confirm(_preview: str) -> bool:
        set_session_user("someone_else")
        return True

    assert _run(tmp_path, assistant, confirm) == "cancelled"
    assert assistant.issued == []


def test_old_desktop_session_cannot_reuse_a_new_selection_of_same_owner(
    tmp_path, owner_session
) -> None:
    set_session_user("someone_else")
    set_session_user(OWNER)

    async def confirm(_preview: str) -> bool:
        raise AssertionError("no review expected")

    with pytest.raises(PermissionError, match="Desktop owner is unavailable"):
        asyncio.run(
            run_resident_typed_plan(
                tmp_path,
                owner=OWNER,
                objective="Read CPU",
                selection_epoch=owner_session,
                confirm=confirm,
            )
        )


@pytest.mark.parametrize(("answer", "expected"), [(b"confirm\n", "approved"), (b"cancel\n", None)])
def test_electron_bridge_carries_one_plan_review(
    tmp_path, owner_session, monkeypatch, answer, expected
) -> None:
    import os

    from bridge import rex_desktop_agent_bridge as desktop_bridge

    monkeypatch.setattr(desktop_bridge, "runtime_root", lambda: tmp_path)
    responses: list[dict] = []
    monkeypatch.setattr(desktop_bridge, "write_response", responses.append)
    assistant = _PlanAssistant(_ledger(tmp_path), [_review("front", "front")])

    async def scenario() -> str:
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        server = CoreServer(
            assistant_factory=lambda: assistant, paths=paths, serve_desktop_agents=True
        )
        await server.start()
        read_fd, write_fd = os.pipe()
        try:
            # Exit order closes the write end first, so the watcher sees EOF
            # before its read end is closed (a blocked read would hang close).
            with (
                os.fdopen(read_fd, "rb", buffering=0) as control,
                os.fdopen(write_fd, "wb", buffering=0) as main_process,
            ):
                main_process.write(answer)
                return await desktop_bridge._invoke(
                    control,
                    {"user": OWNER, "objective": "Unlock", "selection_epoch": owner_session},
                    command="--typed-plan",
                )
        finally:
            await server.close()

    reply = asyncio.run(scenario())

    assert responses[0]["status"] == "preview"
    assert json.loads(responses[0]["preview"])["arguments"] == {"door": "front"}
    if expected is None:
        assert reply == "cancelled" and assistant.issued == []
    else:
        assert reply == "front:approved" and len(assistant.issued) == 1
