"""Connect a repository read to the canonical private unattended grant."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from typing import TypeVar

from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import supports_agent_execution_policy
from rex.agents.run import REPOSITORY_AGENT_SOURCE, AgentOccurrenceClaimed, MonitorOccurrence
from rex.agents.runtime import (
    AgentAdmissionDenied,
    AgentMonitorAdmissionCancelled,
    AgentMonitorGrantDenied,
    AgentRuntime,
)
from rex.agents.store import (
    AgentDefinitionStore,
    AgentDraftConflictError,
    AgentStoreCorruptRecordError,
    definition_revision,
)
from rex.credential_persistence import read_user_secret_reference
from rex.github_archive_enrollment import (
    RepositoryArchiveAppSelection,
    RepositoryArchiveEnrollment,
    enroll_repository_archive_app,
)
from rex.github_observation import (
    RepositoryArchiveObservation,
    RepositoryArchiveTarget,
    _valid_provider_id,
    read_repository_archive,
)
from rex.github_policy import (
    GitHubAuthority,
    GitHubGrant,
    GitHubOperation,
    GrantKind,
    RepositoryPolicy,
)
from rex.identity import validate_user_id
from rex.proactivity.unattended import (
    AgentConsentTarget,
    RepositoryAgentApproval,
    RepositoryAgentTarget,
    UnattendedAuthority,
)
from rex.proactivity.workspace_grant import ResidentWorkspaceGrant
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.scheduler import REPOSITORY_AGENT_JOB_ID, ScheduledJob, ScheduledJobInterrupted, Scheduler

logger = logging.getLogger(__name__)
_POLL_INTERVAL_SECONDS = 60
# Allow jitter around a one-minute poll while requiring a new baseline after a missed poll.
_MAX_SAMPLE_GAP = 90
T = TypeVar("T")


def _require_active_agent(
    owner: str,
    agent: AgentConsentTarget,
    definitions: AgentDefinitionStore,
    require_access: Callable[[], None],
) -> None:
    definition = definitions.get(
        owner, agent.agent_id, actor_user_id=owner, require_current_access=require_access
    )
    # The workspace or authenticated visit can retire while the record is read.
    require_access()
    if (
        definition is None
        or definition.lifecycle_status is not AgentLifecycle.ACTIVE
        or definition.workspace_scope != agent.workspace_scope
        or definition_revision(definition) != agent.definition_digest
    ):
        raise PermissionError("a current active repository agent is required")
    if not supports_agent_execution_policy(definition):
        raise PermissionError("repository agent execution policy is unsupported")


@dataclass(frozen=True, slots=True)
class RepositoryArchiveBaseline:
    approval: RepositoryAgentApproval
    generation: str
    sample: RepositoryArchiveObservation
    observed: float

    def follows(self, previous: RepositoryArchiveBaseline) -> bool:
        return (
            self.approval == previous.approval
            and self.generation == previous.generation
            and timedelta(0)
            < self.sample.sampled_at - previous.sample.sampled_at
            <= timedelta(seconds=_MAX_SAMPLE_GAP)
            and 0 < self.observed - previous.observed <= _MAX_SAMPLE_GAP
        )


def record_repository_archive_sample(
    sample: RepositoryArchiveObservation | None,
    *,
    approval: RepositoryAgentApproval,
    generation: str,
    previous: RepositoryArchiveBaseline | None,
) -> tuple[RepositoryArchiveBaseline | None, MonitorOccurrence | None]:
    """Keep an in-memory baseline and emit an opaque occurrence for a fresh transition."""
    grant = approval.grant
    if (
        sample is None
        or not grant.created_at < sample.sampled_at < grant.expires_at
        or grant.repository_agent_target is None
    ):
        return None, None
    baseline = RepositoryArchiveBaseline(approval, generation, sample, monotonic())
    if previous is None or previous.approval != approval or previous.generation != generation:
        return baseline, None
    if sample.sampled_at <= previous.sample.sampled_at:
        return None, None
    if not baseline.follows(previous) or sample.archived == previous.sample.archived:
        return baseline, None

    binding = grant.repository_agent_target.binding(grant.owner_user_id)
    key = hashlib.sha256(
        f"{binding}:{grant.grant_id}:{sample.sampled_at.isoformat()}:{sample.archived}".encode(
            "ascii"
        )
    ).hexdigest()
    return baseline, MonitorOccurrence(REPOSITORY_AGENT_SOURCE, key, sample.sampled_at)


class RepositoryAgentReview:
    """Prepare and confirm exact consent from a trusted, authenticated owner visit."""

    def __init__(
        self,
        *,
        authority: UnattendedAuthority,
        definitions: AgentDefinitionStore,
        read_workspaces: Callable[[str], frozenset[str]],
        read_github_authority: Callable[[], GitHubAuthority],
        visit_is_current: Callable[[str], bool],
    ) -> None:
        self._authority = authority
        self._definitions = definitions
        self._read_workspaces = read_workspaces
        self._read_github_authority = read_github_authority
        self._visit_is_current = visit_is_current

    def _require_current(self, owner: str, target: RepositoryAgentTarget) -> None:
        workspace = target.agent.workspace_scope

        def require_access() -> None:
            if (
                self._visit_is_current(owner) is not True
                or workspace not in self._read_workspaces(owner)
                or self._visit_is_current(owner) is not True
            ):
                raise PermissionError("repository agent review access changed")

        def require_source() -> None:
            if not target.repository.policy_allows(owner, self._read_github_authority()):
                raise PermissionError("repository metadata grant is unavailable")
            require_access()
            try:
                reference = target.repository.current_vault_reference(owner)
            except (RuntimeError, OSError) as exc:
                raise PermissionError("repository credential is unavailable") from exc
            if reference != target.repository.credential_ref:
                raise PermissionError("repository credential changed")

        _require_active_agent(owner, target.agent, self._definitions, require_access)
        require_source()
        _require_active_agent(owner, target.agent, self._definitions, require_access)
        require_source()
        if self._visit_is_current(owner) is not True:
            raise PermissionError("repository agent review visit ended")

    def prepare(self, owner_user_id: str, target: RepositoryAgentTarget) -> str:
        owner = validate_user_id(owner_user_id)
        self._require_current(owner, target)
        digest = self._authority.review_repository_agent_consent(
            owner_user_id=owner, actor_user_id=owner, target=target
        )
        self._require_current(owner, target)
        return digest

    def confirm(
        self, owner_user_id: str, target: RepositoryAgentTarget, *, confirmed_digest: str
    ) -> RepositoryAgentApproval:
        owner = validate_user_id(owner_user_id)
        # Check the visit before the consent store opens, then recheck within its transaction.
        self._require_current(owner, target)
        return self._authority.set_repository_agent_consent(
            owner_user_id=owner,
            actor_user_id=owner,
            target=target,
            confirmed_digest=confirmed_digest,
            require_current_review=lambda: self._require_current(owner, target),
        )


class RepositoryArchiveEnrollmentReview:
    """Bind a desktop owner's exact preview to archive credential enrollment.

    The trusted desktop caller must retain the preview, obtain fresh native
    confirmation and provide liveness for that particular authenticated visit.
    The digest identifies the selection and carries no approval by itself.
    """

    def __init__(
        self,
        *,
        authority: UnattendedAuthority,
        definitions: AgentDefinitionStore,
        read_workspaces: Callable[[str], frozenset[str]],
        visit_is_current: Callable[[str], bool],
    ) -> None:
        self._authority = authority
        self._definitions = definitions
        self._read_workspaces = read_workspaces
        self._visit_is_current = visit_is_current

    def _require_agent(self, owner: str, agent: AgentConsentTarget) -> None:
        def require_access() -> None:
            if (
                self._visit_is_current(owner) is not True
                or agent.workspace_scope not in self._read_workspaces(owner)
                or self._visit_is_current(owner) is not True
            ):
                raise PermissionError("repository enrollment visit or workspace changed")

        require_access()
        _require_active_agent(owner, agent, self._definitions, require_access)

    def _preview(
        self,
        owner: str,
        agent: AgentConsentTarget,
        repository: str,
        repository_id: int,
        app_id: int,
        installation_id: int,
    ) -> tuple[str, RepositoryArchiveAppSelection, int]:
        # Validate provider fields before any private access.
        enrollment = RepositoryArchiveEnrollment(
            owner, repository, repository_id, installation_id, None
        )
        if not _valid_provider_id(app_id):
            raise ValueError("an exact GitHub App ID is required")
        self._require_agent(owner, agent)
        revision = self._authority.repository_agent_review_revision(
            owner_user_id=owner, actor_user_id=owner
        )
        app_account = f"app-{app_id}"
        signing_key = read_user_secret_reference(
            owner,
            f"github.{app_account}",
            integration="github",
            account=app_account,
            slot="private_key",
        )
        if signing_key is None:
            raise PermissionError("owner's GitHub App signing key is unavailable")
        self._require_agent(owner, agent)
        account = f"repo-{repository_id}"
        old_ref = read_user_secret_reference(
            owner, f"github.{account}", integration="github", account=account, slot="token"
        )
        self._require_agent(owner, agent)
        selection = RepositoryArchiveAppSelection(
            replace(enrollment, previous_reference=old_ref),
            app_id,
            signing_key,
        )
        fields = [
            "askrex-repository-archive-enrollment/v2",
            owner,
            revision,
            agent.to_json(),
            enrollment.repository,
            repository_id,
            installation_id,
            app_id,
            signing_key,
            old_ref,
        ]
        digest = hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("ascii"))
        return digest.hexdigest(), selection, revision

    def prepare(
        self,
        owner: str,
        agent: AgentConsentTarget,
        *,
        repository: str,
        repository_id: int,
        app_id: int,
        installation_id: int,
    ) -> str:
        digest, _, _ = self._preview(
            owner, agent, repository, repository_id, app_id, installation_id
        )
        return digest

    def enroll_after_native_confirmation(
        self,
        owner: str,
        agent: AgentConsentTarget,
        *,
        repository: str,
        repository_id: int,
        app_id: int,
        installation_id: int,
        confirmed_digest: str,
    ) -> RepositoryAgentApproval:
        digest, selection, revision = self._preview(
            owner, agent, repository, repository_id, app_id, installation_id
        )
        if digest != confirmed_digest:
            raise PermissionError("repository enrollment selection changed")

        def current(candidate: RepositoryArchiveAppSelection) -> bool:
            if candidate != selection:
                return False
            self._require_agent(owner, agent)
            return True

        grant = enroll_repository_archive_app(
            selection,
            selection_is_current=current,
            cancelled=lambda: self._visit_is_current(owner) is not True,
        )
        if grant.credential_ref == selection.enrollment.previous_reference:
            raise PermissionError("repository enrollment did not rotate the credential")
        repository_target = RepositoryArchiveTarget(
            selection.enrollment.repository, repository_id, grant.credential_ref, digest
        )
        target = RepositoryAgentTarget(agent, repository_target, installation_id)

        def require_publication() -> None:
            self._require_agent(owner, agent)
            app_account = f"app-{selection.app_id}"
            signing_key = read_user_secret_reference(
                owner,
                f"github.{app_account}",
                integration="github",
                account=app_account,
                slot="private_key",
            )
            if signing_key != selection.signing_key_reference:
                raise PermissionError("repository enrollment credentials changed")
            self._require_agent(owner, agent)
            if repository_target.current_vault_reference(owner) != grant.credential_ref:
                raise PermissionError("repository enrollment credentials changed")
            self._require_agent(owner, agent)

        consent_digest = self._authority.review_repository_agent_consent(
            owner_user_id=owner,
            actor_user_id=owner,
            target=target,
            expected_revision=revision,
        )
        return self._authority.set_repository_agent_consent(
            owner_user_id=owner,
            actor_user_id=owner,
            target=target,
            confirmed_digest=consent_digest,
            require_current_review=require_publication,
            enrollment_grant=grant,
        )


def repository_archive_authority(
    owner: str,
    approval: RepositoryAgentApproval,
    authority: UnattendedAuthority,
    *,
    is_current: Callable[[], bool],
) -> GitHubAuthority:
    """Project live read-only provider policy from the verified owner enrollment."""
    target = approval.grant.repository_agent_target
    if approval.grant.owner_user_id != owner or target is None or target.installation_id is None:
        return GitHubAuthority((), ())
    source = target.repository
    grant = GitHubGrant(
        GrantKind.APP_INSTALLATION,
        source.repository.split("/", 1)[0],
        frozenset({source.repository}),
        {"metadata": "read"},
        approval.grant.expires_at,
        source.credential_ref,
        installation_id=target.installation_id,
        rex_owner_user_id=owner,
        observation_repository_id=source.repository_id,
    )
    policy = RepositoryPolicy(
        source.repository,
        frozenset({GitHubOperation.READ}),
        policy_revision=source.policy_revision,
    )

    def current_grants() -> tuple[GitHubGrant, ...]:
        if is_current() is not True or authority.repository_agent_approval(owner) != approval:
            return ()
        return (grant,) if is_current() is True else ()

    return GitHubAuthority(current_grants, (policy,))


def read_approved_repository_archive(
    owner_user_id: str,
    approval: RepositoryAgentApproval,
    *,
    authority: UnattendedAuthority,
    definitions: AgentDefinitionStore,
    workspace_is_current: Callable[[], bool],
    read_github_authority: Callable[[], GitHubAuthority] | None = None,
    registration_is_current: Callable[[], bool],
    cancelled: Callable[[], bool],
) -> RepositoryArchiveObservation | None:
    """Observe only while the exact owner, workspace, agent and source agree."""
    target = approval.grant.repository_agent_target
    if approval.grant.owner_user_id != owner_user_id or target is None:
        return None

    def registration_current() -> bool:
        return not cancelled() and registration_is_current() is True and not cancelled()

    def require_access() -> None:
        if (
            not registration_current()
            or authority.repository_agent_approval(owner_user_id) != approval
            or not registration_current()
            or not workspace_is_current()
            or not registration_current()
            or authority.repository_agent_approval(owner_user_id) != approval
            or not registration_current()
        ):
            raise PermissionError("repository agent access changed")

    def consent_current(owner: str, repository: RepositoryArchiveTarget) -> bool:
        if owner != owner_user_id or repository != target.repository:
            return False
        require_access()
        try:
            definition = definitions.get(
                owner,
                target.agent.agent_id,
                actor_user_id=owner,
                require_current_access=require_access,
            )
        except AgentStoreCorruptRecordError:
            return False
        require_access()
        return (
            definition is not None
            and definition.lifecycle_status is AgentLifecycle.ACTIVE
            and definition.workspace_scope == target.agent.workspace_scope
            and definition_revision(definition) == target.agent.definition_digest
            and supports_agent_execution_policy(definition)
        )

    return read_repository_archive(
        owner_user_id,
        target.repository,
        read_authority=read_github_authority
        or (
            lambda: repository_archive_authority(
                owner_user_id, approval, authority, is_current=registration_current
            )
        ),
        consent_is_current=consent_current,
        cancelled=cancelled,
    )


def _poll_repository_owner(
    owner: str,
    authority: UnattendedAuthority,
    definitions: AgentDefinitionStore,
    read_workspace_revision: Callable[[str, str], str | None],
    current: Callable[[], bool],
    is_stopping: Callable[[], bool],
) -> (
    tuple[RepositoryAgentApproval, ResidentWorkspaceGrant, RepositoryArchiveObservation | None]
    | None
):
    approval = authority.repository_agent_approval(owner)
    if approval is None:
        return None
    target = approval.grant.repository_agent_target
    if target is None or target.installation_id is None or not current():
        return None
    scope = target.agent.workspace_scope
    revision = read_workspace_revision(owner, scope)
    if revision is None:
        return None
    workspace = ResidentWorkspaceGrant(revision, partial(read_workspace_revision, owner, scope))
    sample = read_approved_repository_archive(
        owner,
        approval,
        authority=authority,
        definitions=definitions,
        workspace_is_current=workspace.is_current,
        registration_is_current=current,
        cancelled=is_stopping,
    )
    return approval, workspace, sample


def install_resident_repository_monitor(
    scheduler: Scheduler,
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    read_workspace_revision: Callable[[str, str], str | None],
    is_stopping: Callable[[], bool],
) -> None:
    """Install the existing scheduler's read-only archive callback on resident Core."""
    schedule = f"interval:{_POLL_INTERVAL_SECONDS}"
    with scheduler.store_transaction():
        if scheduler.get_job(REPOSITORY_AGENT_JOB_ID) is None:
            scheduler.add_job(
                job_id=REPOSITORY_AGENT_JOB_ID,
                name="Resident GitHub archive checks",
                schedule=schedule,
                callback_name=REPOSITORY_AGENT_JOB_ID,
            )

    baselines: dict[str, RepositoryArchiveBaseline] = {}
    pending: dict[str, MonitorOccurrence] = {}

    def registration_current(occurrence: ScheduledJob, generation: str | None) -> bool:
        return (
            generation is not None
            and occurrence.schedule == schedule
            and core_loop.is_running()
            and not is_stopping()
            and scheduler.repository_poll_generation(occurrence) == generation
        )

    def poll(occurrence: ScheduledJob) -> None:
        generation = scheduler.repository_poll_generation(occurrence)
        current = partial(registration_current, occurrence, generation)

        previous, retries = baselines.copy(), pending.copy()
        baselines.clear()
        pending.clear()
        if generation is None or not current():
            raise ScheduledJobInterrupted()
        for owner in authority.repository_agent_candidates():
            if not current():
                break
            try:
                observation = _poll_repository_owner(
                    owner, authority, definitions, read_workspace_revision, current, is_stopping
                )
                if observation is None:
                    continue
                approval, workspace, sample = observation
                prior = previous.get(owner)
                baseline, event = record_repository_archive_sample(
                    sample, approval=approval, generation=generation, previous=prior
                )
                if baseline is None or not current():
                    continue
                baselines[owner] = baseline
                if event is None and prior is not None and baseline.follows(prior):
                    event = retries.get(owner)
                if event is not None and not _settle_repository_occurrence(
                    core_loop,
                    runtime,
                    definitions,
                    authority,
                    owner,
                    approval,
                    event,
                    current,
                    workspace=workspace,
                ):
                    pending[owner] = event
            except Exception as exc:
                logger.warning("Resident repository agent check failed (%s)", type(exc).__name__)
        if not current():
            baselines.clear()
            pending.clear()
            raise ScheduledJobInterrupted()

    scheduler.register_callback(REPOSITORY_AGENT_JOB_ID, poll)


def _settle_repository_occurrence(
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    owner: str,
    approval: RepositoryAgentApproval,
    occurrence: MonitorOccurrence,
    registration_is_current: Callable[[], bool],
    *,
    workspace: ResidentWorkspaceGrant,
) -> bool:
    target = approval.grant.repository_agent_target
    assert target is not None
    policy = repository_archive_authority(
        owner, approval, authority, is_current=registration_is_current
    )

    def consent_is_current() -> bool:
        return (
            registration_is_current()
            and authority.repository_agent_approval(owner) == approval
            and registration_is_current()
        )

    def source_is_current() -> bool:
        return (
            registration_is_current()
            and target.repository.policy_allows(owner, policy)
            and registration_is_current()
            and target.repository.current_vault_reference(owner) == target.repository.credential_ref
            and consent_is_current()
            and workspace.is_current()
            and consent_is_current()
        )

    def is_fresh() -> bool:
        return timedelta(0) <= datetime.now(UTC) - occurrence.due_at <= timedelta(seconds=150)

    def require_access() -> None:
        definitions.require_active_revision(
            target.agent.agent_id,
            actor_user_id=owner,
            workspace_scope=target.agent.workspace_scope,
            expected_revision=target.agent.definition_digest,
            authorize=lambda: is_fresh() and source_is_current() and is_fresh(),
        )

    work = None
    try:
        require_access()
        runtime.reconcile_interrupted(
            owner, workspace_scope=target.agent.workspace_scope, require_current=require_access
        )
        require_access()
        context = TurnContext.create(
            user_id=owner,
            scope=TurnScope.USER,
            source=TurnSource.ASSISTANT,
            device_id=None,
            response_mode=ResponseMode.AUTOMATION,
            authorization=AuthorizationSnapshotRef("repository-agent-monitor", "live-owner-grant"),
            timeout_seconds=30,
        )
        work = runtime.invoke_repository_monitor(
            context,
            approval=approval,
            occurrence=occurrence,
            source_is_current=source_is_current,
            expected_workspace_revision=workspace.revision,
        )
        future = asyncio.run_coroutine_threadsafe(work, core_loop)
    except (AgentDraftConflictError, AgentMonitorGrantDenied):
        return not workspace.changed
    except RuntimeError:
        if work is not None:
            work.close()
        return False
    except (AgentStoreCorruptRecordError, OSError, sqlite3.Error):
        return False
    try:
        # Wait for settlement without raising a timeout reported by the worker.
        future.exception(timeout=35)
    except TimeoutError:
        retry = context.cancellation.cancel("repository_monitor_timeout")
        future.cancel()
        return not retry
    except CancelledError:
        return True

    try:
        future.result()
    except TimeoutError:
        logger.warning("Resident archive agent worker timed out")
    except AgentMonitorAdmissionCancelled as exc:
        if exc.reason == "agent_authority_changed":
            return not workspace.changed
        return exc.reason != "agent_deadline_exceeded"
    except (AgentOccurrenceClaimed, TurnCancelledError, CancelledError):
        return True
    except AgentAdmissionDenied:
        return False
    except AgentMonitorGrantDenied:
        return not workspace.changed
    except PermissionError:
        return True
    return True
