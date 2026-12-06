# OPENCLAW-WRAP: This module will be wrapped around OpenClaw. Preserve public API.

"""Workflow primitives for Rex.

This module defines the core data models for Rex's workflow engine, providing
structured, persistent workflows that can be paused, resumed, and recovered
after restarts.

A workflow consists of ordered steps, each representing an action to be taken.
Steps can have preconditions that must pass before execution and postconditions
that validate the result.

Workflow State:
- Workflows are saved to disk as JSON files in data/workflows/{workflow_id}.json
- State is persisted after each step to enable recovery
- Approvals are tracked via the approval system in data/approvals/

Usage:
    from rex.workflow import Workflow, WorkflowStep
    from rex.contracts import ToolCall

    step = WorkflowStep(
        step_id="step_1",
        description="Get current time",
        tool_call=ToolCall(tool="time_now", args={"location": "Dallas, TX"}),
    )
    workflow = Workflow(
        workflow_id="wf_001",
        title="Example workflow",
        steps=[step],
    )
    workflow.save()
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Literal

from pydantic import BaseModel, Field

from rex.capabilities.registry import get_capability_registry, procedure_dependency_fingerprint
from rex.contracts import ToolCall
from rex.file_transactions import (
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.identity import validate_user_id
from rex.runtime.cancellation import current_turn_cancellation
from rex.runtime.turn import IdentityResolution, ResponseMode, TurnContext, TurnScope, TurnSource
from rex.runtime_paths import users_data_dir

logger = logging.getLogger(__name__)

# Default directories for workflow data
DEFAULT_WORKFLOW_DIR = Path("data/workflows")
DEFAULT_APPROVAL_DIR = Path("data/approvals")


def _utc_now() -> datetime:
    """Return the current UTC datetime."""
    return datetime.now(UTC)


def generate_workflow_id() -> str:
    """Generate a unique workflow ID."""
    return f"wf_{uuid.uuid4().hex[:12]}"


def generate_step_id() -> str:
    """Generate a unique step ID."""
    return f"step_{uuid.uuid4().hex[:8]}"


def generate_approval_id() -> str:
    """Generate a unique approval ID."""
    return f"apr_{uuid.uuid4().hex[:12]}"


class StepResult(BaseModel):
    """Result of executing a workflow step.

    Captures the outcome of a step execution including success/failure,
    output data, and any error information.
    """

    step_id: str = Field(
        ...,
        description="ID of the step that was executed",
    )
    success: bool = Field(
        ...,
        description="Whether the step executed successfully",
    )
    output: dict[str, Any] | None = Field(
        default=None,
        description="Output data from the step execution",
    )
    error: str | None = Field(
        default=None,
        description="Error message if the step failed",
    )
    executed_at: datetime = Field(
        default_factory=_utc_now,
        description="When the step was executed",
    )
    skipped: bool = Field(
        default=False,
        description="Whether the step was skipped (e.g., idempotency check)",
    )
    skip_reason: str | None = Field(
        default=None,
        description="Reason the step was skipped",
    )


class WorkflowStep(BaseModel):
    """A single step in a workflow.

    Each step represents an action to be taken, optionally with a tool call.
    Steps can have preconditions (evaluated before execution) and postconditions
    (evaluated after execution) to control flow and validate results.

    Preconditions and postconditions are callable names that can be resolved
    at runtime. They receive the workflow state and return True/False.
    """

    step_id: str = Field(
        default_factory=generate_step_id,
        description="Unique identifier for this step",
    )
    description: str = Field(
        ...,
        description="Human-readable description of what this step does",
    )
    tool_call: ToolCall | None = Field(
        default=None,
        description="Tool call to execute for this step",
    )
    precondition: str | None = Field(
        default=None,
        description="Name of precondition function to evaluate before execution. "
        "If the precondition returns False, the step is skipped.",
    )
    postcondition: str | None = Field(
        default=None,
        description="Name of postcondition function to evaluate after execution. "
        "If the postcondition returns False, the step is marked as failed.",
    )
    idempotency_key: str | None = Field(
        default=None,
        description="Key for idempotency checking. If a step with the same key "
        "was already executed successfully, it will be skipped.",
    )
    result: StepResult | None = Field(
        default=None,
        description="Result of step execution, populated after the step runs",
    )
    requires_approval: bool = Field(
        default=False,
        description="Whether this step requires explicit approval before execution",
    )
    approval_id: str | None = Field(
        default=None,
        description="ID of the approval request if approval was required",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "step_id": "step_001",
                    "description": "Get current time in Dallas",
                    "tool_call": {
                        "tool": "time_now",
                        "args": {"location": "Dallas, TX"},
                    },
                    "idempotency_key": "get_time_dallas",
                }
            ]
        }
    }

    def approval_digest(self) -> str:
        definition = self.model_dump(
            mode="json",
            include={
                "description",
                "tool_call",
                "precondition",
                "postcondition",
                "idempotency_key",
            },
        )
        serialized = json.dumps(definition, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def validate_inputs(self) -> list[str]:
        """Validate the step's inputs and return a list of error messages.

        Returns:
            A list of validation error strings. Empty list means valid.
        """
        errors: list[str] = []
        if not self.description.strip():
            errors.append(f"Step {self.step_id}: description must not be empty")
        if self.tool_call is not None and not self.tool_call.tool.strip():
            errors.append(f"Step {self.step_id}: tool_call.tool must not be empty")
        return errors


class WorkflowApproval(BaseModel):
    """An approval request for a workflow step.

    Approvals gate execution of risky steps. They are persisted to disk
    and decided through the pending approval transition.
    """

    approval_id: str = Field(
        default_factory=generate_approval_id,
        description="Unique identifier for this approval",
    )
    workflow_id: str = Field(
        ...,
        description="ID of the workflow this approval belongs to",
    )
    step_id: str = Field(
        ...,
        description="ID of the step requiring approval",
    )
    status: Literal["pending", "approved", "denied", "expired"] = Field(
        default="pending",
        description="Current status of the approval",
    )
    reason: str | None = Field(
        default=None,
        description="Reason for the approval decision",
    )
    requested_by: str | None = Field(
        default=None,
        description="Who/what requested this approval (e.g., 'workflow_runner')",
    )
    decided_by: str | None = Field(
        default=None,
        description="Who made the approval decision",
    )
    requested_at: datetime = Field(
        default_factory=_utc_now,
        description="When the approval was requested",
    )
    decided_at: datetime | None = Field(
        default=None,
        description="When the approval decision was made",
    )
    used_at: datetime | None = Field(
        default=None,
        description="When this approval was durably claimed for tool dispatch",
    )
    step_description: str | None = Field(
        default=None,
        description="Description of the step for context",
    )
    tool_call_summary: str | None = Field(
        default=None,
        description="Summary of the tool call for context",
    )
    step_digest: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="Digest of the reviewed step definition",
    )
    owner_user_id: str | None = Field(default=None, frozen=True)

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "approval_id": "apr_001",
                    "workflow_id": "wf_001",
                    "step_id": "step_001",
                    "status": "pending",
                    "requested_by": "workflow_runner",
                    "step_description": "Send email to user",
                }
            ]
        }
    }

    @staticmethod
    def _path(
        approval_id: str, approval_dir: Path | str | None, *, check_lock: bool = False
    ) -> Path:
        if (
            not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", approval_id)
            or PureWindowsPath(f"{approval_id}.json").is_reserved()
        ):
            raise ValueError("invalid workflow approval ID")
        directory = Path(approval_dir) if approval_dir is not None else DEFAULT_APPROVAL_DIR
        path = directory / f"{approval_id}.json"
        if (
            is_redirected_path(directory)
            or is_redirected_path(path)
            or (check_lock and is_redirected_path(lock_path_for(path)))
        ):
            raise ValueError("invalid workflow approval path")
        return path

    def save(self, approval_dir: Path | str | None = None) -> Path:
        """Save the approval to disk.

        Args:
            approval_dir: Directory to save approvals. Defaults to data/approvals.

        Returns:
            Path to the saved approval file.
        """
        if self.owner_user_id is not None:
            raise ValueError("Private workflow reviews require owner-scoped storage")
        file_path = self._path(self.approval_id, approval_dir)
        atomic_write_text(file_path, self.model_dump_json(indent=2))
        return file_path

    def create(self, approval_dir: Path | str | None = None) -> Path:
        """Issue a pending approval without replacing a prior decision or claim."""
        if (
            self.owner_user_id is not None
            or self.status != "pending"
            or self.decided_at is not None
            or self.used_at is not None
        ):
            raise ValueError("A fresh pending workflow approval is required")
        path = self._path(self.approval_id, approval_dir, check_lock=True)
        with file_transaction(path):
            self._path(self.approval_id, approval_dir, check_lock=True)
            if path.exists():
                raise FileExistsError("Workflow approval ID already exists")
            atomic_write_text(path, self.model_dump_json(indent=2))
        return path

    @classmethod
    def load(
        cls,
        approval_id: str,
        approval_dir: Path | str | None = None,
    ) -> WorkflowApproval | None:
        """Load an approval from disk.

        Args:
            approval_id: ID of the approval to load.
            approval_dir: Directory containing approvals. Defaults to data/approvals.

        Returns:
            The loaded WorkflowApproval or None if not found.
        """
        try:
            file_path = cls._path(approval_id, approval_dir)
        except (OSError, ValueError):
            return None

        approval = cls._read_record(file_path, approval_id)
        if approval is None or approval.owner_user_id is not None:
            return None
        return approval

    @classmethod
    def _read_record(
        cls, path: Path, approval_id: str, *, strict: bool = False
    ) -> WorkflowApproval | None:
        try:
            approval = cls.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            if strict:
                raise
            logger.warning("Could not read workflow approval")
            return None
        if approval.approval_id != approval_id:
            logger.warning("Workflow approval record does not match its reference")
            return None
        return approval

    @classmethod
    def decide(
        cls,
        approval_id: str,
        *,
        status: Literal["approved", "denied"],
        decided_by: str,
        reason: str | None,
        approval_dir: Path | str | None,
    ) -> bool:
        """Record the first decision on a pending approval across Core processes."""
        try:
            path = cls._path(approval_id, approval_dir, check_lock=True)
            if not path.is_file():
                return False
            with file_transaction(path):
                cls._path(approval_id, approval_dir, check_lock=True)
                approval = cls.load(approval_id, approval_dir)
                if approval is None or approval.status != "pending":
                    return False
                approval.status = status
                approval.decided_by = decided_by
                approval.reason = reason
                approval.decided_at = _utc_now()
                approval.save(approval_dir)
        except (OSError, ValueError):
            logger.warning("Could not record workflow approval decision")
            return False
        return True

    def consume(self, approval_dir: Path | str) -> bool:
        """Claim the exact approved record before a tool can be dispatched."""
        if self.status != "approved" or self.used_at is not None:
            return False
        try:
            path = self._path(self.approval_id, approval_dir, check_lock=True)
            with file_transaction(path):
                self._path(self.approval_id, approval_dir, check_lock=True)
                current = self.load(self.approval_id, approval_dir)
                if current is None or current != self:
                    return False
                current.used_at = _utc_now()
                current.save(approval_dir)
        except (OSError, ValueError):
            logger.warning("Could not claim workflow approval for dispatch")
            return False
        return True


class Workflow(BaseModel):
    """A workflow representing a sequence of steps to be executed.

    Workflows are the primary unit of execution in the workflow engine.
    They maintain state including:
    - Current step index (for pause/resume)
    - Execution status
    - Intermediate values in the state dict
    - History of executed steps

    Workflows can be saved to and loaded from JSON files, enabling
    persistence across restarts and recovery from failures.
    """

    workflow_id: str = Field(
        default_factory=generate_workflow_id,
        description="Unique identifier for this workflow",
    )
    title: str = Field(
        ...,
        description="Human-readable title describing the workflow",
    )
    created_at: datetime = Field(
        default_factory=_utc_now,
        description="When the workflow was created",
    )
    updated_at: datetime = Field(
        default_factory=_utc_now,
        description="When the workflow was last updated",
    )
    status: Literal["draft", "queued", "running", "blocked", "completed", "failed", "canceled"] = (
        Field(
            default="queued",
            description="Current status of the workflow",
        )
    )
    steps: list[WorkflowStep] = Field(
        default_factory=list,
        description="Ordered list of steps in the workflow",
    )
    current_step_index: int = Field(
        default=0,
        description="Index of the next step to execute (0-based)",
    )
    idempotency_key: str | None = Field(
        default=None,
        description="Global idempotency key for the entire workflow",
    )
    state: dict[str, Any] = Field(
        default_factory=dict,
        description="Dictionary for storing intermediate values between steps",
    )
    blocking_approval_id: str | None = Field(
        default=None,
        description="ID of the approval that is blocking this workflow",
    )
    error: str | None = Field(
        default=None,
        description="Error message if the workflow failed",
    )
    requested_by: str | None = Field(
        default=None,
        description="Who/what created this workflow",
    )
    owner_user_id: str | None = Field(default=None, frozen=True)
    completed_at: datetime | None = Field(
        default=None,
        description="When the workflow completed",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "workflow_id": "wf_001",
                    "title": "Morning routine workflow",
                    "status": "queued",
                    "steps": [
                        {
                            "step_id": "step_001",
                            "description": "Get current time",
                            "tool_call": {"tool": "time_now", "args": {}},
                        }
                    ],
                }
            ]
        }
    }

    def is_finished(self) -> bool:
        """Check if the workflow has finished (completed, failed, or canceled)."""
        return self.status in ("completed", "failed", "canceled")

    def is_blocked(self) -> bool:
        """Check if the workflow is blocked waiting for approval."""
        return self.status == "blocked"

    def current_step(self) -> WorkflowStep | None:
        """Get the current step to execute, or None if finished."""
        if self.current_step_index >= len(self.steps):
            return None
        return self.steps[self.current_step_index]

    def advance(self) -> bool:
        """Advance to the next step.

        Returns:
            True if there is a next step, False if workflow is complete.
        """
        self.current_step_index += 1
        self.updated_at = _utc_now()

        if self.current_step_index >= len(self.steps):
            self.status = "completed"
            self.completed_at = _utc_now()
            return False
        return True

    def mark_blocked(self, approval_id: str) -> None:
        """Mark the workflow as blocked pending approval."""
        self.status = "blocked"
        self.blocking_approval_id = approval_id
        self.updated_at = _utc_now()

    def mark_failed(self, error: str) -> None:
        """Mark the workflow as failed with an error message."""
        self.status = "failed"
        self.error = error
        self.completed_at = _utc_now()
        self.updated_at = _utc_now()

    def mark_running(self) -> None:
        """Mark the workflow as running."""
        self.status = "running"
        self.blocking_approval_id = None
        self.updated_at = _utc_now()

    def mark_canceled(self) -> None:
        """Mark the workflow as canceled."""
        self.status = "canceled"
        self.completed_at = _utc_now()
        self.updated_at = _utc_now()

    def get_executed_idempotency_keys(self) -> set[str]:
        """Get the set of idempotency keys for successfully executed steps."""
        keys: set[str] = set()
        for step in self.steps:
            if step.idempotency_key and step.result is not None and step.result.success:
                keys.add(step.idempotency_key)
        return keys

    @staticmethod
    def record_path(workflow_id: str, workflow_dir: Path | str | None = None) -> Path:
        if (
            not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", workflow_id)
            or PureWindowsPath(f"{workflow_id}.json").is_reserved()
        ):
            raise ValueError("invalid workflow ID")
        directory = Path(workflow_dir) if workflow_dir is not None else DEFAULT_WORKFLOW_DIR
        return directory / f"{workflow_id}.json"

    def save(self, workflow_dir: Path | str | None = None) -> Path:
        """Save the workflow to disk.

        Args:
            workflow_dir: Directory to save workflows. Defaults to data/workflows.

        Returns:
            Path to the saved workflow file.
        """
        self.require_legacy_workflow()
        file_path = self.record_path(self.workflow_id, workflow_dir)
        with file_transaction(file_path):
            atomic_write_text(file_path, self.model_dump_json(indent=2))
        logger.debug("Saved workflow %s to %s", self.workflow_id, file_path)
        return file_path

    def require_legacy_workflow(self) -> None:
        """Keep private drafts outside the legacy local executor and its store."""
        if self.owner_user_id is not None or self.status == "draft":
            raise ValueError("Private workflow drafts cannot be run by the local executor")

    @classmethod
    def _owned_path(cls, owner: str, workflow_id: str) -> Path:
        root = users_data_dir()
        owner_dir = root / owner
        directory = owner_dir / "workflows"
        path = cls.record_path(workflow_id, directory)
        if any(is_redirected_path(part) for part in (owner_dir, directory, path)):
            raise ValueError("invalid private workflow path")
        return path

    @staticmethod
    def _desktop_owner(context: TurnContext) -> str:
        from rex.agents.invocation import current_agent_invocation

        if (
            context.source is not TurnSource.ELECTRON
            or context.scope is not TurnScope.USER
            or context.identity_resolution is not IdentityResolution.EXPLICIT
            or context.response_mode is ResponseMode.AUTOMATION
            or current_turn_cancellation() is not context.cancellation
            or current_agent_invocation() is not None
        ):
            raise PermissionError("A current authenticated desktop owner turn is required")
        context.cancellation.raise_if_cancelled()
        return validate_user_id(context.user_id)

    def save_owned_draft(self, context: TurnContext) -> Workflow:
        """Save a fresh plan within the current trusted desktop owner's turn."""
        owner = self._desktop_owner(context)
        self.require_legacy_workflow()
        if (
            self.status != "queued"
            or self.current_step_index
            or self.state
            or self.blocking_approval_id is not None
            or self.completed_at is not None
            or self.error is not None
            or any(step.result is not None or step.approval_id is not None for step in self.steps)
        ):
            raise ValueError("A new workflow plan is required")

        now = _utc_now()
        draft = self.model_copy(
            deep=True,
            update={
                "owner_user_id": owner,
                "workflow_id": generate_workflow_id(),
                "requested_by": None,
                "created_at": now,
                "updated_at": now,
                "status": "draft",
            },
        )
        path = self._owned_path(owner, draft.workflow_id)
        lock_path = lock_path_for(path)
        if is_redirected_path(lock_path):
            raise ValueError("invalid private workflow path")

        def require_current_target() -> None:
            self._desktop_owner(context)
            if self._owned_path(owner, draft.workflow_id) != path or is_redirected_path(lock_path):
                raise ValueError("invalid private workflow path")
            if path.exists():
                raise FileExistsError("Private workflow ID already exists")
            context.cancellation.raise_if_cancelled()

        with file_transaction(path):
            require_current_target()
            atomic_write_text(
                path, draft.model_dump_json(indent=2), before_replace=require_current_target
            )
        return draft

    @staticmethod
    def _owned_review_path(owner: str, approval_id: str, *, check_lock: bool = False) -> Path:
        owner_dir = users_data_dir() / owner
        if is_redirected_path(owner_dir):
            raise ValueError("invalid private workflow owner path")
        return WorkflowApproval._path(approval_id, owner_dir / "approvals", check_lock=check_lock)

    @staticmethod
    def _review_step(draft: Workflow | None, step_id: str) -> WorkflowStep | None:
        if draft is None or draft.current_step_index != 0 or draft.blocking_approval_id is not None:
            return None
        step = draft.current_step()
        if (
            step is None
            or step.step_id != step_id
            or step.tool_call is None
            or step.result is not None
            or step.approval_id is not None
        ):
            return None
        return step

    @staticmethod
    def _owned_review_id(
        owner: str, draft: Workflow, step: WorkflowStep, digest: str
    ) -> str | None:
        binding_parts: list[object] = [owner, draft.model_dump(mode="json"), step.step_id, digest]
        # The reviewed light executor is the supported private workflow mutation path.
        if step.tool_call is not None and step.tool_call.tool == "home_assistant_call_service":
            card = get_capability_registry().get(step.tool_call.tool)
            if card is None or card.operation != "mutation" or card.risk == "prohibited":
                return None
            dependency = procedure_dependency_fingerprint((card,))
            if dependency is None:
                return None
            binding_parts.append(dependency)
        binding = json.dumps(binding_parts, sort_keys=True, separators=(",", ":"))
        return f"apr_{hashlib.sha256(binding.encode('utf-8')).hexdigest()[:32]}"

    @classmethod
    def request_owned_step_review(
        cls,
        workflow_id: str,
        step_id: str,
        context: TurnContext,
        *,
        expected_digest: str | None = None,
    ) -> WorkflowApproval:
        """Record a desktop owner review bound to a step and its saved draft revision."""
        owner = cls._desktop_owner(context)
        draft = cls._read_owned_draft(owner, workflow_id)
        step = cls._review_step(draft, step_id)
        if draft is None or step is None:
            raise ValueError("Current private workflow step is unavailable")
        digest = step.approval_digest()
        if expected_digest is not None and digest != expected_digest:
            raise ValueError("Saved workflow step changed since preview")
        # Retrying the same request must find the same record and preserve any later decision.
        approval_id = cls._owned_review_id(owner, draft, step, digest)
        if approval_id is None:
            raise ValueError("Current private workflow capability is unavailable")
        path = cls._owned_review_path(owner, approval_id, check_lock=True)
        with file_transaction(path):
            cls._desktop_owner(context)
            if cls._owned_review_path(owner, approval_id, check_lock=True) != path:
                raise ValueError("invalid private workflow approval path")
            current = cls._read_owned_draft(owner, workflow_id)
            if current is None or cls._owned_review_id(owner, current, step, digest) != approval_id:
                raise ValueError("Current private workflow draft or capability changed")
            if path.exists():
                existing = WorkflowApproval._read_record(path, approval_id)
                if existing is None or (
                    existing.owner_user_id,
                    existing.workflow_id,
                    existing.step_id,
                    existing.step_digest,
                ) != (owner, workflow_id, step_id, digest):
                    raise FileExistsError("Private workflow approval ID already exists")
                context.cancellation.raise_if_cancelled()
                return existing
            approval = WorkflowApproval(
                approval_id=approval_id,
                workflow_id=workflow_id,
                step_id=step_id,
                owner_user_id=owner,
                requested_by="desktop_review",
                step_description=step.description,
                step_digest=digest,
            )
            context.cancellation.raise_if_cancelled()
            atomic_write_text(path, approval.model_dump_json(indent=2))
        return approval

    @classmethod
    def record_owned_step_review_decision(
        cls,
        approval_id: str,
        context: TurnContext,
        *,
        expected_digest: str,
        decision: Literal["approved", "denied"],
    ) -> WorkflowApproval:
        """Record the first decision within an authenticated desktop owner turn."""
        owner = cls._desktop_owner(context)
        if (
            decision not in {"approved", "denied"}
            or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
            or not re.fullmatch(r"apr_[0-9a-f]{32}", approval_id)
        ):
            raise ValueError("A current workflow review and valid decision are required")
        path = cls._owned_review_path(owner, approval_id, check_lock=True)
        if not path.is_file():
            raise ValueError("Current private workflow review is unavailable")
        with file_transaction(path):
            cls._desktop_owner(context)
            if cls._owned_review_path(owner, approval_id, check_lock=True) != path:
                raise ValueError("invalid private workflow approval path")
            pending = cls._read_owned_review(owner, approval_id, strict=True)
            if pending is None or pending[0].step_digest != expected_digest:
                raise ValueError("Current private workflow review is unavailable")
            decided = pending[0].model_copy(
                update={"status": decision, "decided_by": owner, "decided_at": _utc_now()}
            )
            context.cancellation.raise_if_cancelled()
            atomic_write_text(path, decided.model_dump_json(indent=2))
            if WorkflowApproval._read_record(path, approval_id, strict=True) != decided:
                raise OSError("Private workflow decision readback did not match")
        return decided

    @classmethod
    def load_approved_single_step(
        cls, approval_id: str, expected_digest: str, *, actor_user_id: str
    ) -> WorkflowStep:
        """Read the current reviewed step without consuming the foreground approval."""
        owner = validate_user_id(actor_user_id)
        review = cls._read_owned_review(owner, approval_id, status="approved", strict=True)
        return cls._approved_single_step(review, expected_digest)

    @classmethod
    def require_current_claimed_step(
        cls, approval_id: str, expected_digest: str, *, actor_user_id: str
    ) -> WorkflowStep:
        """Revalidate the consumed review against the current private draft."""
        owner = validate_user_id(actor_user_id)
        review = cls._read_owned_review(
            owner, approval_id, status="approved", claimed=True, strict=True
        )
        try:
            return cls._approved_single_step(review, expected_digest)
        except ValueError as exc:
            raise PermissionError("Claimed private workflow review is no longer current") from exc

    @staticmethod
    def _approved_single_step(
        review: tuple[WorkflowApproval, Workflow] | None, expected_digest: str
    ) -> WorkflowStep:
        unavailable = "Approved private workflow review is unavailable"
        if review is None:
            raise ValueError(unavailable)
        approval, draft = review
        if (
            approval.step_digest != expected_digest
            or len(draft.steps) != 1
            or draft.state
            or draft.completed_at is not None
            or draft.error is not None
        ):
            raise ValueError(unavailable)
        return draft.steps[0]

    @classmethod
    def claim_owned_step_review(
        cls,
        approval_id: str,
        context: TurnContext,
        *,
        expected_digest: str,
        validate_step: Callable[[WorkflowStep], None] | None = None,
    ) -> WorkflowStep:
        """Durably consume an exact approved single-step draft for a desktop caller."""
        owner = cls._desktop_owner(context)
        unavailable = "Approved private workflow review is unavailable"
        if not re.fullmatch(r"apr_[0-9a-f]{32}", approval_id) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_digest
        ):
            raise ValueError(unavailable)
        path = cls._owned_review_path(owner, approval_id, check_lock=True)
        if not path.is_file():
            raise ValueError(unavailable)
        with file_transaction(path):
            cls._desktop_owner(context)
            if cls._owned_review_path(owner, approval_id, check_lock=True) != path:
                raise ValueError("invalid private workflow approval path")
            review = cls._read_owned_review(owner, approval_id, status="approved", strict=True)
            if review is None:
                raise ValueError(unavailable)
            approval = review[0]
            step = cls._approved_single_step(review, expected_digest)
            if validate_step is not None:
                validate_step(step.model_copy(deep=True))
                if (
                    cls._owned_review_path(owner, approval_id, check_lock=True) != path
                    or cls._read_owned_review(owner, approval_id, status="approved", strict=True)
                    != review
                ):
                    raise ValueError(unavailable)
            claimed = approval.model_copy(update={"used_at": _utc_now()})
            context.cancellation.raise_if_cancelled()
            atomic_write_text(path, claimed.model_dump_json(indent=2))
            if (
                cls._owned_review_path(owner, approval_id, check_lock=True) != path
                or WorkflowApproval._read_record(path, approval_id, strict=True) != claimed
            ):
                raise OSError("Private workflow claim readback did not match")
        return step

    @classmethod
    def load_owned_step_review(
        cls,
        approval_id: str,
        *,
        actor_user_id: str,
        status: Literal["pending", "approved"] = "pending",
    ) -> WorkflowApproval | None:
        """Read an unconsumed owner review while its saved step is still current."""
        owner = validate_user_id(actor_user_id)
        review = cls._read_owned_review(owner, approval_id, status=status)
        return review[0] if review is not None else None

    @classmethod
    def _read_owned_review(
        cls,
        owner: str,
        approval_id: str,
        *,
        status: Literal["pending", "approved"] = "pending",
        claimed: bool = False,
        strict: bool = False,
    ) -> tuple[WorkflowApproval, Workflow] | None:
        path = cls._owned_review_path(owner, approval_id)
        approval = WorkflowApproval._read_record(path, approval_id, strict=strict)
        if (
            approval is None
            or approval.owner_user_id != owner
            or approval.status != status
            or (approval.used_at is not None) != claimed
            or approval.requested_at.utcoffset() is None
            or not re.fullmatch(r"wf_[0-9a-f]{12}", approval.workflow_id)
        ):
            return None
        if status == "pending":
            if approval.decided_at is not None or approval.decided_by is not None:
                return None
        elif (
            approval.requested_by != "desktop_review"
            or approval.decided_by != owner
            or approval.decided_at is None
            or approval.decided_at.utcoffset() is None
            or approval.decided_at < approval.requested_at
        ):
            return None
        if approval.used_at is not None and (
            approval.decided_at is None
            or approval.used_at.utcoffset() is None
            or approval.used_at < approval.decided_at
        ):
            return None
        draft = cls._read_owned_draft(owner, approval.workflow_id, strict=strict)
        if draft is None:
            return None
        step = cls._review_step(draft, approval.step_id)
        if step is None or approval.step_description != step.description:
            return None
        digest = step.approval_digest()
        if approval.step_digest != digest or approval_id != cls._owned_review_id(
            owner, draft, step, digest
        ):
            return None
        return approval, draft

    @classmethod
    def list_owned_step_reviews(
        cls,
        *,
        actor_user_id: str,
        after: str = "",
        limit: int = 21,
        status: Literal["pending", "approved"] = "pending",
    ) -> list[tuple[WorkflowApproval, Workflow]]:
        """Read a bounded page of unconsumed exact-step reviews and their drafts."""
        owner = validate_user_id(actor_user_id)
        directory = cls._owned_review_path(owner, "apr_page").parent
        try:
            with os.scandir(directory) as entries:
                ids = sorted(
                    entry.name[:-5]
                    for entry in entries
                    if re.fullmatch(r"apr_[0-9a-f]{32}\.json", entry.name)
                    and entry.name[:-5] > after
                    and entry.is_file(follow_symlinks=False)
                )
        except FileNotFoundError:
            return []

        reviews = []
        for approval_id in ids:
            review = cls._read_owned_review(owner, approval_id, status=status, strict=True)
            if review is not None:
                reviews.append(review)
                if len(reviews) == limit:
                    break
        return reviews

    @classmethod
    def load(
        cls,
        workflow_id: str,
        workflow_dir: Path | str | None = None,
    ) -> Workflow | None:
        """Load a workflow from disk by ID.

        Args:
            workflow_id: ID of the workflow to load.
            workflow_dir: Directory containing workflows. Defaults to data/workflows.

        Returns:
            The loaded Workflow or None if not found.
        """
        try:
            file_path = cls.record_path(workflow_id, workflow_dir)
        except ValueError:
            return None

        workflow = cls._read_record(file_path, workflow_id)
        if workflow is None or workflow.owner_user_id is not None or workflow.status == "draft":
            return None
        return workflow

    @classmethod
    def load_owned_draft(cls, workflow_id: str, *, actor_user_id: str) -> Workflow | None:
        """Return an exact, privately stored draft to the authenticated owner."""
        owner = validate_user_id(actor_user_id)
        return cls._read_owned_draft(owner, workflow_id)

    @classmethod
    def _read_owned_draft(
        cls, owner: str, workflow_id: str, *, strict: bool = False
    ) -> Workflow | None:
        path = cls._owned_path(owner, workflow_id)
        workflow = cls._read_record(path, workflow_id, strict=strict)
        if workflow is None or workflow.owner_user_id != owner or workflow.status != "draft":
            return None
        return workflow

    @classmethod
    def list_owned_drafts(
        cls, *, actor_user_id: str, after: str = "", limit: int = 21
    ) -> list[Workflow]:
        """Read a bounded page of private drafts in stable workflow ID order."""
        owner = validate_user_id(actor_user_id)
        directory = cls._owned_path(owner, "wf_page").parent
        try:
            with os.scandir(directory) as entries:
                ids = sorted(
                    entry.name[:-5]
                    for entry in entries
                    if re.fullmatch(r"wf_[0-9a-f]{12}\.json", entry.name)
                    and entry.name[:-5] > after
                    and entry.is_file(follow_symlinks=False)
                )
        except FileNotFoundError:
            return []

        drafts = []
        for workflow_id in ids:
            draft = cls._read_owned_draft(owner, workflow_id, strict=True)
            if draft is not None:
                drafts.append(draft)
                if len(drafts) == limit:
                    break
        return drafts

    @classmethod
    def _read_record(
        cls, file_path: Path, workflow_id: str, *, strict: bool = False
    ) -> Workflow | None:
        try:
            with open(file_path, encoding="utf-8") as f:
                workflow = cls.model_validate_json(f.read())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            if strict:
                raise
            logger.warning("Could not read workflow record")
            return None
        if workflow.workflow_id != workflow_id:
            logger.warning("Workflow record does not match its reference")
            return None
        return workflow

    @classmethod
    def load_from_file(cls, file_path: Path | str) -> Workflow:
        """Load a workflow from a specific file path.

        Args:
            file_path: Path to the workflow JSON file.

        Returns:
            The loaded Workflow.

        Raises:
            FileNotFoundError: If the file doesn't exist.
            ValueError: If the file contains invalid JSON or workflow data.
        """
        file_path = Path(file_path)
        if not file_path.exists():
            raise FileNotFoundError(f"Workflow file not found: {file_path}")

        try:
            with open(file_path, encoding="utf-8") as f:
                content = f.read()
        except OSError as e:
            raise ValueError(f"Failed to read workflow file: {e}") from e

        try:
            workflow = cls.model_validate_json(content)
            workflow.require_legacy_workflow()
            return workflow
        except Exception as e:
            raise ValueError(f"Invalid workflow JSON: {e}") from e

    @classmethod
    def list_workflows(
        cls,
        workflow_dir: Path | str | None = None,
        status: str | None = None,
    ) -> list[Workflow]:
        """List all workflows in the workflow directory.

        Args:
            workflow_dir: Directory containing workflows. Defaults to data/workflows.
            status: Optional status filter.

        Returns:
            List of workflows.
        """
        if workflow_dir is None:
            workflow_dir = DEFAULT_WORKFLOW_DIR
        workflow_dir = Path(workflow_dir)

        if not workflow_dir.exists():
            return []

        workflows = []
        for file_path in workflow_dir.glob("*.json"):
            workflow = cls.load(file_path.stem, workflow_dir)
            if workflow is not None and (status is None or workflow.status == status):
                workflows.append(workflow)

        return sorted(workflows, key=lambda w: w.created_at, reverse=True)


# Type alias for condition functions
ConditionFunc = Callable[[dict[str, Any]], bool]


# Registry of condition functions
_condition_registry: dict[str, ConditionFunc] = {}


def register_condition(name: str, func: ConditionFunc) -> None:
    """Register a condition function by name.

    Condition functions are used for preconditions and postconditions
    in workflow steps. They receive the workflow state dict and return
    True if the condition passes, False otherwise.

    Args:
        name: Name to register the function under.
        func: The condition function.
    """
    _condition_registry[name] = func
    logger.debug("Registered condition function: %s", name)


def get_condition(name: str) -> ConditionFunc | None:
    """Get a registered condition function by name.

    Args:
        name: Name of the condition function.

    Returns:
        The condition function or None if not found.
    """
    return _condition_registry.get(name)


def clear_condition_registry() -> None:
    """Clear all registered condition functions."""
    _condition_registry.clear()


# Built-in condition functions
def _always_true(state: dict[str, Any]) -> bool:
    """Condition that always returns True."""
    return True


def _always_false(state: dict[str, Any]) -> bool:
    """Condition that always returns False."""
    return False


def _state_has_key(key: str) -> ConditionFunc:
    """Create a condition that checks if a key exists in state."""

    def check(state: dict[str, Any]) -> bool:
        return key in state

    return check


# Register built-in conditions
register_condition("always_true", _always_true)
register_condition("always_false", _always_false)


def validate_workflow_steps(workflow: Workflow) -> dict[str, list[str]]:
    """Validate the inputs of every step in a workflow.

    Args:
        workflow: The workflow whose steps to validate.

    Returns:
        Mapping of step_id to a list of validation error strings.
        Empty dict means all steps are valid.
    """
    errors: dict[str, list[str]] = {}
    for step in workflow.steps:
        step_errors = step.validate_inputs()
        if step_errors:
            errors[step.step_id] = step_errors
    return errors


__all__ = [
    "WorkflowStep",
    "Workflow",
    "WorkflowApproval",
    "StepResult",
    "generate_workflow_id",
    "generate_step_id",
    "generate_approval_id",
    "register_condition",
    "get_condition",
    "clear_condition_registry",
    "ConditionFunc",
    "DEFAULT_WORKFLOW_DIR",
    "DEFAULT_APPROVAL_DIR",
    "validate_workflow_steps",
]
