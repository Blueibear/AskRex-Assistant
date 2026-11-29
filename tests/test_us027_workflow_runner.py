"""Tests for US-027: Workflow runner.

Acceptance Criteria:
- workflows executed
- step transitions work
- errors handled
- Typecheck passes
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from rex.contracts import ToolCall
from rex.policy import PolicyDecision
from rex.workflow import (
    Workflow,
    WorkflowApproval,
    WorkflowStep,
    clear_condition_registry,
    register_condition,
)
from rex.workflow_runner import (
    RunResult,
    WorkflowRunner,
    approve_workflow,
    deny_workflow,
    list_pending_approvals,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_step(**kwargs: object) -> WorkflowStep:
    kwargs.setdefault("description", "test step")  # type: ignore[attr-defined]
    return WorkflowStep(**kwargs)  # type: ignore[arg-type]


def make_workflow(**kwargs: object) -> Workflow:
    kwargs.setdefault("title", "test workflow")  # type: ignore[attr-defined]
    return Workflow(**kwargs)  # type: ignore[arg-type]


def make_allowed_policy() -> MagicMock:
    engine = MagicMock()
    decision = PolicyDecision(allowed=True, reason="allowed", denied=False, requires_approval=False)
    engine.decide.return_value = decision
    return engine


def make_denied_policy() -> MagicMock:
    engine = MagicMock()
    decision = PolicyDecision(allowed=False, reason="denied", denied=True, requires_approval=False)
    engine.decide.return_value = decision
    return engine


def make_approval_policy() -> MagicMock:
    engine = MagicMock()
    decision = PolicyDecision(
        allowed=False, reason="requires approval", denied=False, requires_approval=True
    )
    engine.decide.return_value = decision
    return engine


def make_audit_logger() -> MagicMock:
    return MagicMock()


# ---------------------------------------------------------------------------
# Workflows executed
# ---------------------------------------------------------------------------


class TestWorkflowsExecuted:
    def test_empty_workflow_completes(self) -> None:
        wf = make_workflow(steps=[])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_allowed_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            result = runner.run()
        assert result.status == "completed"
        assert result.steps_executed == 0
        assert result.steps_total == 0

    def test_single_step_no_tool_completes(self) -> None:
        step = make_step(step_id="s1")
        wf = make_workflow(steps=[step])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_allowed_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            result = runner.run()
        assert result.status == "completed"
        assert result.steps_executed == 1

    def test_single_step_with_tool_executes(self) -> None:
        tool_call = ToolCall(tool="echo", args={"msg": "hello"})
        step = make_step(step_id="s1", tool_call=tool_call)
        wf = make_workflow(steps=[step])
        with tempfile.TemporaryDirectory() as tmp:
            with patch("rex.workflow_runner.execute_tool", return_value={"result": "ok"}):
                runner = WorkflowRunner(
                    wf,
                    policy_engine=make_allowed_policy(),
                    audit_logger=make_audit_logger(),
                    workflow_dir=tmp,
                    approval_dir=tmp,
                )
                result = runner.run()
        assert result.status == "completed"
        assert result.steps_executed == 1

    def test_multi_step_workflow_completes(self) -> None:
        steps = [make_step(step_id=f"s{i}") for i in range(3)]
        wf = make_workflow(steps=steps)
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_allowed_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            result = runner.run()
        assert result.status == "completed"
        assert result.steps_executed == 3

    def test_run_result_has_correct_fields(self) -> None:
        step = make_step(step_id="s1")
        wf = make_workflow(steps=[step])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_allowed_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            result = runner.run()
        assert isinstance(result, RunResult)
        assert result.workflow_id == wf.workflow_id
        assert result.steps_total == 1
        assert result.error is None
        assert result.blocking_approval_id is None


# ---------------------------------------------------------------------------
# Step transitions work
# ---------------------------------------------------------------------------


class TestStepTransitions:
    def test_workflow_advances_through_steps(self) -> None:
        tool_call = ToolCall(tool="echo", args={})
        steps = [make_step(step_id=f"s{i}", tool_call=tool_call) for i in range(3)]
        wf = make_workflow(steps=steps)
        executed_tools: list[str] = []

        def fake_execute_tool(
            call: dict,
            context: dict,
            **kwargs: object,
        ) -> dict:
            executed_tools.append(call["tool"])
            return {"ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            with patch("rex.workflow_runner.execute_tool", side_effect=fake_execute_tool):
                runner = WorkflowRunner(
                    wf,
                    policy_engine=make_allowed_policy(),
                    audit_logger=make_audit_logger(),
                    workflow_dir=tmp,
                    approval_dir=tmp,
                )
                result = runner.run()
        assert result.steps_executed == 3
        assert len(executed_tools) == 3

    def test_workflow_status_becomes_completed(self) -> None:
        step = make_step(step_id="s1")
        wf = make_workflow(steps=[step])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_allowed_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            runner.run()
        assert wf.status == "completed"

    def test_pre_step_hook_called(self) -> None:
        visited: list[str] = []
        step = make_step(step_id="s1")
        wf = make_workflow(steps=[step])

        def hook(s: WorkflowStep) -> None:
            visited.append(s.step_id)

        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_allowed_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
                pre_step_hook=hook,
            )
            runner.run()
        assert "s1" in visited

    def test_before_and_after_tool_call_hooks_called(self) -> None:
        before_calls: list[str] = []
        after_calls: list[str] = []
        tool_call = ToolCall(tool="echo", args={})
        step = make_step(step_id="s1", tool_call=tool_call)
        wf = make_workflow(steps=[step])

        def before_hook(s: WorkflowStep) -> None:
            before_calls.append(s.step_id)

        def after_hook(s: WorkflowStep, r: object) -> None:
            after_calls.append(s.step_id)

        with tempfile.TemporaryDirectory() as tmp:
            with patch("rex.workflow_runner.execute_tool", return_value={"ok": True}):
                runner = WorkflowRunner(
                    wf,
                    policy_engine=make_allowed_policy(),
                    audit_logger=make_audit_logger(),
                    workflow_dir=tmp,
                    approval_dir=tmp,
                    before_tool_call_hook=before_hook,
                    after_tool_call_hook=after_hook,
                )
                runner.run()
        assert "s1" in before_calls
        assert "s1" in after_calls

    def test_precondition_false_skips_step(self) -> None:
        clear_condition_registry()
        register_condition("always_false", lambda state: False)

        tool_call = ToolCall(tool="echo", args={})
        step = make_step(step_id="s1", tool_call=tool_call, precondition="always_false")
        wf = make_workflow(steps=[step])

        executed = []

        def fake_execute_tool(call: dict, context: dict, **kwargs: object) -> dict:
            executed.append(True)
            return {"ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            with patch("rex.workflow_runner.execute_tool", side_effect=fake_execute_tool):
                runner = WorkflowRunner(
                    wf,
                    policy_engine=make_allowed_policy(),
                    audit_logger=make_audit_logger(),
                    workflow_dir=tmp,
                    approval_dir=tmp,
                )
                result = runner.run()

        # Step was skipped (not a failure)
        assert result.status == "completed"
        assert len(executed) == 0
        clear_condition_registry()

    def test_idempotency_key_skips_duplicate(self) -> None:
        from rex.workflow import StepResult

        tool_call = ToolCall(tool="echo", args={})
        # A "previous" step that already ran successfully with the same key
        prev_step = make_step(step_id="s0", tool_call=tool_call, idempotency_key="key_abc")
        prev_step.result = StepResult(step_id="s0", success=True)
        # The step we want to skip
        step = make_step(step_id="s1", tool_call=tool_call, idempotency_key="key_abc")
        wf = make_workflow(steps=[prev_step, step])
        # Start at step index 1 (s0 already done, s1 is next)
        wf.current_step_index = 1

        executed = []

        def fake_execute_tool(call: dict, context: dict, **kwargs: object) -> dict:
            executed.append(True)
            return {"ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            with patch("rex.workflow_runner.execute_tool", side_effect=fake_execute_tool):
                runner = WorkflowRunner(
                    wf,
                    policy_engine=make_allowed_policy(),
                    audit_logger=make_audit_logger(),
                    workflow_dir=tmp,
                    approval_dir=tmp,
                )
                result = runner.run()

        assert result.status == "completed"
        assert len(executed) == 0


# ---------------------------------------------------------------------------
# Errors handled
# ---------------------------------------------------------------------------


class TestErrorsHandled:
    def test_denied_step_fails_workflow(self) -> None:
        tool_call = ToolCall(tool="echo", args={})
        step = make_step(step_id="s1", tool_call=tool_call)
        wf = make_workflow(steps=[step])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_denied_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            result = runner.run()
        assert result.status == "failed"
        assert result.error is not None

    def test_tool_exception_fails_step(self) -> None:
        tool_call = ToolCall(tool="echo", args={})
        step = make_step(step_id="s1", tool_call=tool_call)
        wf = make_workflow(steps=[step])

        def failing_execute_tool(call: dict, context: dict, **kwargs: object) -> dict:
            raise RuntimeError("tool crashed")

        with tempfile.TemporaryDirectory() as tmp:
            with patch("rex.workflow_runner.execute_tool", side_effect=failing_execute_tool):
                runner = WorkflowRunner(
                    wf,
                    policy_engine=make_allowed_policy(),
                    audit_logger=make_audit_logger(),
                    workflow_dir=tmp,
                    approval_dir=tmp,
                )
                result = runner.run()
        assert result.status == "failed"
        assert "tool crashed" in (result.error or "")

    def test_tool_error_result_fails_step(self) -> None:
        tool_call = ToolCall(tool="echo", args={})
        step = make_step(step_id="s1", tool_call=tool_call)
        wf = make_workflow(steps=[step])

        def error_execute_tool(call: dict, context: dict, **kwargs: object) -> dict:
            return {"error": {"message": "something went wrong"}}

        with tempfile.TemporaryDirectory() as tmp:
            with patch("rex.workflow_runner.execute_tool", side_effect=error_execute_tool):
                runner = WorkflowRunner(
                    wf,
                    policy_engine=make_allowed_policy(),
                    audit_logger=make_audit_logger(),
                    workflow_dir=tmp,
                    approval_dir=tmp,
                )
                result = runner.run()
        assert result.status == "failed"
        assert "something went wrong" in (result.error or "")

    def test_approval_required_blocks_workflow(self) -> None:
        tool_call = ToolCall(tool="echo", args={})
        step = make_step(step_id="s1", tool_call=tool_call)
        wf = make_workflow(steps=[step])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_approval_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            result = runner.run()
        assert result.status == "blocked"
        assert result.blocking_approval_id is not None

    def test_resume_with_approved_approval_completes(self) -> None:
        tool_call = ToolCall(tool="echo", args={})
        step = make_step(step_id="s1", tool_call=tool_call)
        wf = make_workflow(steps=[step])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_approval_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=Path(tmp),
                approval_dir=Path(tmp),
            )
            blocked_result = runner.run()
            assert blocked_result.status == "blocked"
            approval_id = blocked_result.blocking_approval_id
            assert approval_id is not None

            # Approve it
            approve_workflow(approval_id, approval_dir=tmp)

            # Now resume with allowed policy so execution proceeds
            runner.policy_engine = make_allowed_policy()
            with patch("rex.workflow_runner.execute_tool", return_value={"ok": True}):
                resume_result = runner.resume()
        assert resume_result.status == "completed"

    def test_resume_with_denied_approval_fails(self) -> None:
        tool_call = ToolCall(tool="echo", args={})
        step = make_step(step_id="s1", tool_call=tool_call)
        wf = make_workflow(steps=[step])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_approval_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=Path(tmp),
                approval_dir=Path(tmp),
            )
            blocked_result = runner.run()
            assert blocked_result.status == "blocked"
            approval_id = blocked_result.blocking_approval_id
            assert approval_id is not None

            deny_workflow(approval_id, reason="not allowed", approval_dir=tmp)
            resume_result = runner.resume()
        assert resume_result.status == "failed"

    @pytest.mark.parametrize(
        "change", ["workflow", "step", "arguments", "precondition", "postcondition", "idempotency"]
    )
    @pytest.mark.parametrize("entry", ["run", "resume"])
    def test_changed_approval_binding_does_not_release_step(
        self, tmp_path: Path, change: str, entry: str
    ) -> None:
        step = make_step(step_id="s1", tool_call=ToolCall(tool="echo", args={"text": "first"}))
        workflow = make_workflow(steps=[step])
        workflow_dir = tmp_path / "workflows"
        approval_dir = tmp_path / "approvals"
        runner = WorkflowRunner(
            workflow,
            policy_engine=make_approval_policy(),
            audit_logger=make_audit_logger(),
            workflow_dir=workflow_dir,
            approval_dir=approval_dir,
        )
        approval_id = runner.run().blocking_approval_id
        assert approval_id is not None
        assert approve_workflow(approval_id, approval_dir=approval_dir)
        approved = WorkflowApproval.load(approval_id, approval_dir)
        assert approved is not None
        if change == "workflow":
            approved.workflow_id = "another-workflow"
        elif change == "step":
            approved.step_id = "another-step"
        elif change == "arguments":
            workflow.steps[0].tool_call = ToolCall(tool="echo", args={"text": "changed"})
        elif change == "precondition":
            workflow.steps[0].precondition = "always_true"
        elif change == "postcondition":
            workflow.steps[0].postcondition = "always_true"
        else:
            workflow.steps[0].idempotency_key = "different_idempotency_key"
        approved.save(approval_dir)
        if entry == "run":
            # A restart may restore the running state saved by resume before dispatch.
            workflow.mark_running()
        workflow.save(workflow_dir)
        restored = Workflow.load(workflow.workflow_id, workflow_dir)
        assert restored is not None
        runner.workflow = restored

        with (
            patch("rex.workflow_runner.get_condition", return_value=lambda _: True),
            patch("rex.workflow_runner.execute_tool", return_value={"ok": True}) as execute,
        ):
            result = runner.resume() if entry == "resume" else runner.run()
        assert result.status == "blocked"
        assert result.blocking_approval_id != approval_id
        execute.assert_not_called()

    @pytest.mark.parametrize("legacy_status", ["pending", "approved", "denied", "expired"])
    def test_legacy_approval_cannot_authorize_a_step_without_its_full_binding(
        self, tmp_path: Path, legacy_status: str
    ) -> None:
        workflow = make_workflow(steps=[make_step(tool_call=ToolCall(tool="time_now", args={}))])
        runner = WorkflowRunner(
            workflow,
            policy_engine=make_approval_policy(),
            audit_logger=make_audit_logger(),
            workflow_dir=tmp_path / "workflows",
            approval_dir=tmp_path / "approvals",
        )
        original = runner.run().blocking_approval_id
        assert original is not None
        path = runner.approval_dir / f"{original}.json"
        record = WorkflowApproval.load(original, runner.approval_dir)
        assert record is not None
        path.write_text(
            record.model_copy(update={"status": legacy_status}).model_dump_json(
                exclude={"step_digest"}
            ),
            encoding="utf-8",
        )

        with patch("rex.workflow_runner.execute_tool", return_value={"ok": True}) as execute:
            result = runner.resume()

        if legacy_status in {"pending", "approved"}:
            assert result.status == "blocked"
            assert result.blocking_approval_id != original
        else:
            assert result.status == "failed"
        execute.assert_not_called()

    def test_workflow_hook_cannot_change_an_approved_tool_call(self, tmp_path: Path) -> None:
        step = make_step(tool_call=ToolCall(tool="echo", args={"options": {"text": "first"}}))
        workflow = make_workflow(steps=[step])

        def change_call(current_step: WorkflowStep) -> None:
            assert current_step.tool_call is not None
            current_step.tool_call.args["options"]["text"] = "changed"

        runner = WorkflowRunner(
            workflow,
            policy_engine=make_approval_policy(),
            audit_logger=make_audit_logger(),
            workflow_dir=tmp_path / "workflows",
            approval_dir=tmp_path / "approvals",
            before_tool_call_hook=change_call,
        )
        original = runner.run().blocking_approval_id
        assert original is not None
        assert approve_workflow(original, approval_dir=runner.approval_dir)
        with patch("rex.workflow_runner.execute_tool", return_value={"ok": True}) as execute:
            result = runner.resume()
        assert result.status == "blocked"
        assert result.blocking_approval_id != original
        execute.assert_not_called()

    @pytest.mark.parametrize("field", ["precondition", "postcondition"])
    def test_missing_declared_condition_blocks_preview_and_dispatch(
        self, tmp_path: Path, field: str
    ) -> None:
        step = make_step(tool_call=ToolCall(tool="echo", args={}))
        setattr(step, field, "unavailable_condition")
        workflow = make_workflow(steps=[step])
        runner = WorkflowRunner(
            workflow,
            policy_engine=make_allowed_policy(),
            audit_logger=make_audit_logger(),
            workflow_dir=tmp_path / "workflows",
            approval_dir=tmp_path / "approvals",
        )
        preview = runner.dry_run()
        with patch("rex.workflow_runner.execute_tool", return_value={"ok": True}) as execute:
            result = runner.run()

        assert not preview.would_complete
        assert not preview.steps[0].would_execute
        assert result.status == "failed"
        assert result.error == f"Workflow {field} is unavailable."
        execute.assert_not_called()

    @pytest.mark.parametrize("approval_record", ["claimed", "legacy", "missing"])
    def test_approved_dispatch_is_not_repeated_after_result_save_failure(
        self, tmp_path: Path, approval_record: str
    ) -> None:
        workflow = Workflow(
            title="Single dispatch", steps=[make_step(tool_call=ToolCall(tool="time_now", args={}))]
        )
        workflow_dir = tmp_path / "workflows"
        approval_dir = tmp_path / "approvals"
        runner = WorkflowRunner(
            workflow,
            policy_engine=make_approval_policy(),
            audit_logger=MagicMock(),
            workflow_dir=workflow_dir,
            approval_dir=approval_dir,
        )
        approval_id = runner.run().blocking_approval_id
        assert approval_id is not None
        assert approve_workflow(approval_id, approval_dir=approval_dir)

        def save_until_dispatch(instance: Workflow, directory: Path) -> Path:
            if instance.status == "completed":
                raise OSError("could not save the result")
            return original_save(instance, directory)

        original_save = Workflow.save
        with patch("rex.workflow_runner.execute_tool", return_value={"ok": True}) as execute:
            with patch.object(Workflow, "save", save_until_dispatch):
                with pytest.raises(OSError, match="could not save the result"):
                    runner.resume()
            if approval_record == "legacy":
                approval = WorkflowApproval.load(approval_id, approval_dir)
                assert approval is not None
                (approval_dir / f"{approval_id}.json").write_text(
                    approval.model_dump_json(exclude={"used_at"}), encoding="utf-8"
                )
            elif approval_record == "missing":
                (approval_dir / f"{approval_id}.json").unlink()
            persisted = Workflow.load(workflow.workflow_id, workflow_dir)
            assert persisted is not None
            recovered = WorkflowRunner(
                persisted,
                policy_engine=make_approval_policy(),
                audit_logger=MagicMock(),
                workflow_dir=workflow_dir,
                approval_dir=approval_dir,
            ).run()

        execute.assert_called_once()
        assert recovered.status == "failed"
        assert recovered.error is not None and "The tool outcome is unknown." in recovered.error

    @pytest.mark.parametrize("change", ["policy", "step"])
    def test_changes_during_approval_claim_prevent_dispatch(
        self, tmp_path: Path, change: str
    ) -> None:
        workflow = Workflow(
            title="Current policy", steps=[make_step(tool_call=ToolCall(tool="time_now", args={}))]
        )
        policy_engine = make_approval_policy()
        runner = WorkflowRunner(
            workflow,
            policy_engine=policy_engine,
            audit_logger=MagicMock(),
            workflow_dir=tmp_path / "workflows",
            approval_dir=tmp_path / "approvals",
        )
        approval_id = runner.run().blocking_approval_id
        assert approval_id is not None
        assert approve_workflow(approval_id, approval_dir=runner.approval_dir)
        consume = WorkflowApproval.consume

        def claim_then_change(approval: WorkflowApproval, directory: Path) -> bool:
            claimed = consume(approval, directory)
            if change == "policy":
                policy_engine.decide.return_value = PolicyDecision(
                    allowed=False, denied=True, reason="Permission withdrawn"
                )
            else:
                workflow.steps[0].idempotency_key = "different_idempotency_key"
            return claimed

        with (
            patch.object(WorkflowApproval, "consume", claim_then_change),
            patch("rex.workflow_runner.execute_tool") as execute,
        ):
            result = runner.resume()

        execute.assert_not_called()
        assert result.status == "failed"
        assert result.error == (
            "Denied by policy: Permission withdrawn"
            if change == "policy"
            else "The approved workflow step changed before dispatch."
        )
        stored = WorkflowApproval.load(approval_id, runner.approval_dir)
        assert stored is not None and stored.used_at is not None

    def test_stale_resume_preserves_the_committed_result(self, tmp_path: Path) -> None:
        workflow = Workflow(
            title="Single dispatch", steps=[make_step(tool_call=ToolCall(tool="time_now", args={}))]
        )
        runner = WorkflowRunner(
            workflow,
            policy_engine=make_approval_policy(),
            audit_logger=MagicMock(),
            workflow_dir=tmp_path / "workflows",
            approval_dir=tmp_path / "approvals",
        )
        approval_id = runner.run().blocking_approval_id
        assert approval_id is not None
        assert approve_workflow(approval_id, approval_dir=runner.approval_dir)
        stale = WorkflowRunner(
            workflow.model_copy(deep=True),
            policy_engine=runner.policy_engine,
            audit_logger=runner.audit_logger,
            workflow_dir=runner.workflow_dir,
            approval_dir=runner.approval_dir,
        )

        with patch("rex.workflow_runner.execute_tool", return_value={"ok": True}) as execute:
            assert runner.resume().status == "completed"
            duplicate = stale.resume()

        execute.assert_called_once()
        assert duplicate.status == "completed"
        assert duplicate.steps_executed == 0
        assert Workflow.load(workflow.workflow_id, runner.workflow_dir) == workflow

    def test_resume_non_blocked_raises(self) -> None:
        wf = make_workflow(steps=[])
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf,
                policy_engine=make_allowed_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            runner.run()  # completes

        with pytest.raises(ValueError, match="Cannot resume"):
            runner.resume()

    def test_list_pending_approvals_returns_pending(self) -> None:
        make_workflow(steps=[make_step(step_id="s1")])
        wf_blocked = make_workflow(
            steps=[make_step(step_id="s1", tool_call=ToolCall(tool="echo", args={}))]
        )
        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkflowRunner(
                wf_blocked,
                policy_engine=make_approval_policy(),
                audit_logger=make_audit_logger(),
                workflow_dir=tmp,
                approval_dir=tmp,
            )
            runner.run()
            pending = list_pending_approvals(approval_dir=tmp)
        assert len(pending) == 1
        assert pending[0].status == "pending"
