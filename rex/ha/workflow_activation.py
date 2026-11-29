"""Execute one reviewed private light step through canonical Home Assistant readback."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from collections.abc import Callable

from rex.assistant_errors import ConfigurationError
from rex.capabilities.registry import get_capability_registry, procedure_dependency_fingerprint
from rex.ha.mutation_service import HAMutation, HAMutationResult, HAMutationService, HAOutcome
from rex.permissions import Permission, get_permissions
from rex.policy_engine import get_policy_engine
from rex.proactivity.unattended import UnattendedAuthority, UnattendedGrant
from rex.procedural_memory import ProceduralMemory, ProcedureDefinition, ProcedureRecord
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import (
    ScheduledJob,
    ScheduledJobDeferred,
    ScheduledJobInterrupted,
    ScheduledLightRegistration,
    Scheduler,
)
from rex.scheduler import ScheduledLightBinding as ScheduledLightBinding
from rex.tools.execution import ToolOperation, ToolRisk
from rex.workflow import Workflow, WorkflowStep


class ReviewedLightAlreadyScheduled(PermissionError):
    """The recurring schedule owns this exact review until it is removed."""


def _light_mutation(
    step: WorkflowStep,
    context: TurnContext,
    *,
    request_id: str | None = None,
    review_binding: str | None = None,
    review_plan_id: str | None = None,
) -> HAMutation:
    action = re.fullmatch(r"Turn (on|off) (light\.[a-z0-9_]{1,122})", step.description)
    tool = step.tool_call
    if (
        action is None
        or not step.requires_approval
        or tool is None
        or tool.tool != "home_assistant_call_service"
        or tool.args != {"domain": "light", "service": f"turn_{action[1]}", "entity_id": action[2]}
        or step.precondition is not None
        or step.postcondition is not None
        or step.idempotency_key is not None
    ):
        raise ValueError("Only the reviewed single light power step can run here")
    return HAMutation(
        context.user_id,
        action[2],
        "light",
        f"turn_{action[1]}",
        {},
        request_id or f"workflow:{context.turn_id}",
        review_binding=review_binding,
        review_plan_id=review_plan_id,
    )


def _check_light_policy(step: WorkflowStep, context: TurnContext) -> None:
    mutation = _light_mutation(step, context)
    assert step.tool_call is not None
    decision = get_policy_engine().decide(
        step.tool_call, {"domain": mutation.domain, "target": mutation.entity_id}
    )
    if decision.denied or not (decision.allowed or decision.requires_approval):
        raise PermissionError("Current policy denied the workflow step")


def _require_home_control(context: TurnContext) -> None:
    permissions = set(get_permissions(context.user_id))
    if permissions.isdisjoint({Permission.ha_control, Permission.admin}):
        raise PermissionError("Current Home Assistant control permission is required")


def _check_deadline(context: TurnContext) -> None:
    if context.deadline_monotonic_ns is not None and (
        time.monotonic_ns() >= context.deadline_monotonic_ns
    ):
        context.cancellation.cancel("deadline_exceeded")
    context.cancellation.raise_if_cancelled()


def _require_current_connection(
    expected_connection: str | None, current_connection: Callable[[], str | None]
) -> None:
    if expected_connection is None or current_connection() != expected_connection:
        raise PermissionError("The reviewed Home Assistant connection is no longer current")


def _current_light_step(context: TurnContext, binding: ScheduledLightBinding) -> WorkflowStep:
    step = Workflow.load_approved_single_step(
        binding.approval_id, binding.step_digest, actor_user_id=context.user_id
    )
    _check_light_policy(step, context)
    _require_home_control(context)
    _check_deadline(context)
    return step


def preview_reviewed_light_schedule(context: TurnContext, binding: ScheduledLightBinding) -> str:
    """Return the exact action for a trusted desktop schedule confirmation."""

    def run(_: object) -> str:
        Workflow._desktop_owner(context)
        return _current_light_step(context, binding).description

    return TurnEngine().execute(context, run)


def grant_reviewed_light_schedule(
    context: TurnContext,
    binding: ScheduledLightBinding,
    *,
    authority: UnattendedAuthority,
    has_current_consent: Callable[[ScheduledLightBinding], bool],
    current_connection: Callable[[], str | None],
) -> UnattendedGrant:
    """Persist exact consent through a trusted desktop caller inside its live turn.

    The caller collects separate native confirmation before invoking this function.
    Its callback rechecks that exact confirmation and visit under the grant lock.
    """

    def run(_: object) -> UnattendedGrant:
        owner = Workflow._desktop_owner(context)

        def require_current_consent() -> None:
            if has_current_consent(binding) is not True:
                raise PermissionError(
                    "Separate current owner consent is required for this schedule"
                )
            Workflow._desktop_owner(context)
            _require_current_connection(binding.connection_digest, current_connection)
            _current_light_step(context, binding)

        return authority.grant_scheduled_light(
            owner_user_id=owner,
            actor_user_id=owner,
            binding_digest=binding.digest(),
            first_run=binding.first_run,
            require_current_consent=require_current_consent,
        )

    return TurnEngine().execute(context, run)


def register_reviewed_light_schedule(
    context: TurnContext,
    binding: ScheduledLightBinding,
    grant_id: str,
    *,
    authority: UnattendedAuthority,
    scheduler: Scheduler,
    is_current_owner: Callable[[], bool],
    current_connection: Callable[[], str | None],
) -> ScheduledJob:
    """Schedule the exact reviewed step under separate, current unattended consent."""

    def run(_: object) -> ScheduledJob:
        owner = Workflow._desktop_owner(context)
        registration = ScheduledLightRegistration(owner, grant_id, binding)

        def check_registration() -> bool:
            try:
                _current_light_step(context, binding)
                allowed = (
                    authority.admit_scheduled_light(owner, grant_id, binding.digest())[1]
                    is not None
                    and is_current_owner() is True
                )
                _require_current_connection(binding.connection_digest, current_connection)
                _require_home_control(context)
                _check_deadline(context)
                return allowed and is_current_owner() is True
            except PermissionError:
                return False

        job = scheduler.add_scheduled_light(registration, check_registration=check_registration)
        if job is None or not check_registration():
            raise PermissionError("Current owner consent is required to schedule this step")
        return job

    return TurnEngine().execute(context, run)


def install_scheduled_light_callback(
    scheduler: Scheduler,
    authority: UnattendedAuthority,
    *,
    service: Callable[[str, str], HAMutationService],
    current_connection: Callable[[], str | None],
    is_stopping: Callable[[], bool] = lambda: False,
) -> None:
    """Bind due occurrences to the canonical light executor on the scheduler worker."""

    def turn(registration: ScheduledLightRegistration) -> TurnContext:
        return TurnContext.create(
            user_id=registration.owner_user_id,
            scope=TurnScope.USER,
            source=TurnSource.ASSISTANT,
            device_id=None,
            response_mode=ResponseMode.AUTOMATION,
            authorization=AuthorizationSnapshotRef("scheduled-light", "live-owner-grant"),
            timeout_seconds=30,
        )

    def admit(job: ScheduledJob) -> bool:
        registration = job.scheduled_light
        if registration is None or is_stopping():
            return False
        try:
            _current_light_step(turn(registration), registration.binding)
            _require_current_connection(registration.binding.connection_digest, current_connection)
            return (
                authority.admit_scheduled_light(
                    registration.owner_user_id, registration.grant_id, registration.binding.digest()
                )[1]
                is not None
            )
        except (ConfigurationError, OSError, sqlite3.Error, ValueError):
            return False

    def dispatch(job: ScheduledJob) -> None:
        registration = job.scheduled_light
        if registration is None:
            raise ScheduledJobDeferred
        context = turn(registration)
        owner = registration.owner_user_id
        binding = registration.binding
        digest = binding.digest()
        started = False

        def run(_: object) -> None:
            _, ticket = authority.admit_scheduled_light(owner, registration.grant_id, digest)
            if ticket is None:
                raise ScheduledJobDeferred

            def check(*, for_dispatch: bool) -> WorkflowStep:
                if (
                    is_stopping()
                    or not scheduler.light_occurrence_is_current(job, for_dispatch=for_dispatch)
                    or not authority.recheck(ticket).allowed
                ):
                    raise PermissionError("Scheduled light authority is no longer current")
                _require_current_connection(binding.connection_digest, current_connection)
                return _current_light_step(context, binding)

            def before_write() -> None:
                nonlocal started
                check(for_dispatch=True)
                started = True

            step = check(for_dispatch=True)
            connection_digest = binding.connection_digest
            assert connection_digest is not None
            occurrence = hashlib.sha256(
                f"{job.job_id}:{job.next_run.isoformat()}".encode("ascii")
            ).hexdigest()
            result = service(owner, connection_digest).execute(
                _light_mutation(
                    step, context, request_id=f"scheduled-light:{occurrence}", review_binding=digest
                ),
                require_dispatch_authority=before_write,
                require_readback_authority=lambda: check(for_dispatch=False),
            )
            check(for_dispatch=False)
            if result.status is not HAOutcome.VERIFIED:
                if started or result.status is HAOutcome.ATTEMPTED_UNVERIFIED:
                    raise ScheduledJobInterrupted
                raise ScheduledJobDeferred

        try:
            TurnEngine().execute(context, run)
        except (ScheduledJobDeferred, ScheduledJobInterrupted):
            raise
        except Exception:
            if started:
                raise ScheduledJobInterrupted from None
            raise ScheduledJobDeferred from None

    scheduler.register_scheduled_light_callback(dispatch, check_admission=admit)


def execute_approved_light_step(
    context: TurnContext,
    approval_id: str,
    expected_digest: str,
    *,
    service: HAMutationService,
    is_current_owner: Callable[[], bool],
    expected_connection: str,
    current_connection: Callable[[], str | None],
) -> HAMutationResult:
    """Run an exact step after a trusted desktop caller confirms this execution."""

    def check_owner() -> None:
        if is_current_owner() is not True:
            raise PermissionError("A current authenticated desktop owner turn is required")
        _check_deadline(context)

    def check_step(step: WorkflowStep) -> None:
        _check_light_policy(step, context)
        check_owner()
        _require_home_control(context)
        _require_current_connection(expected_connection, current_connection)

    def run(_: object) -> HAMutationResult:
        from rex.scheduler import get_scheduler

        owner = Workflow._desktop_owner(context)
        scheduler = get_scheduler()
        step: WorkflowStep | None = None
        denied: PermissionError | None = None
        # Use the same lock as recurring registration through the durable claim.
        with scheduler.store_transaction(reading=True):
            scheduled = any(
                registration.owner_user_id == owner
                and registration.binding.approval_id == approval_id
                for job in scheduler.list_jobs()
                if (registration := job.scheduled_light) is not None
            )
            if not scheduled:
                try:
                    step = Workflow.claim_owned_step_review(
                        approval_id,
                        context,
                        expected_digest=expected_digest,
                        validate_step=check_step,
                    )
                except PermissionError as exc:
                    # Scheduler transactions translate OSError into store errors.
                    denied = exc
        if denied is not None:
            raise denied
        if step is None:
            check_owner()
            raise ReviewedLightAlreadyScheduled("Remove the existing light schedule first")

        def require_current_step() -> None:
            check_step(step)
            Workflow.require_current_claimed_step(approval_id, expected_digest, actor_user_id=owner)
            _check_deadline(context)

        result = service.execute(
            _light_mutation(
                step,
                context,
                review_binding=f"{approval_id}:{expected_digest}:{expected_connection}",
                review_plan_id=approval_id,
            ),
            require_dispatch_authority=require_current_step,
            require_readback_authority=require_current_step,
        )
        require_current_step()
        return result

    return TurnEngine().execute(context, run)


def learn_approved_light_step(
    context: TurnContext,
    approval_id: str,
    expected_digest: str,
    action_id: str,
    *,
    service: HAMutationService,
    memory: ProceduralMemory,
    has_current_learning_consent: Callable[[], bool],
    expected_connection: str,
    current_connection: Callable[[], str | None],
) -> ProcedureRecord:
    """Stage a private procedure after separate desktop learning consent."""

    def run(_: object) -> ProcedureRecord:
        owner = Workflow._desktop_owner(context)
        if not action_id.startswith("workflow:"):
            raise ValueError("A reviewed workflow action is required")

        def require_authority() -> None:
            Workflow._desktop_owner(context)
            _check_deadline(context)
            if has_current_learning_consent() is not True:
                raise PermissionError("Current owner consent to learn the procedure is required")
            _require_home_control(context)
            _require_current_connection(expected_connection, current_connection)
            _check_deadline(context)

        require_authority()
        step = Workflow.require_current_claimed_step(
            approval_id, expected_digest, actor_user_id=owner
        )
        _check_light_policy(step, context)
        assert step.tool_call is not None
        tool_id = step.tool_call.tool
        registry = get_capability_registry()
        card = registry.get(tool_id)
        if (
            card is None
            or card.procedure_version is None
            or card.operation != "mutation"
            or card.risk == "prohibited"
        ):
            raise PermissionError("The workflow capability cannot verify procedures")
        fingerprint = procedure_dependency_fingerprint((card,))
        assert fingerprint is not None

        def require_review() -> None:
            require_authority()
            _check_light_policy(step, context)
            Workflow.require_current_claimed_step(approval_id, expected_digest, actor_user_id=owner)
            if registry.get(tool_id) != card:
                raise PermissionError("The reviewed workflow capability changed")
            require_authority()

        return memory._learn_from_reviewed_mutation(
            service,
            _light_mutation(
                step,
                context,
                request_id=action_id,
                review_binding=f"{approval_id}:{expected_digest}:{expected_connection}",
                review_plan_id=approval_id,
            ),
            ProcedureDefinition(
                name="Reviewed light power",
                capabilities=(tool_id,),
                required_permissions=card.required_permissions,
                operation=ToolOperation.MUTATION,
                risk=ToolRisk(card.risk),
                version=card.procedure_version,
                dependency_fingerprint=fingerprint,
                steps=(tool_id,),
            ),
            require_current_authority=require_review,
        )

    return TurnEngine().execute(context, run)
