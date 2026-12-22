"""Narrow canonical tool decisions for authenticated agent invocations."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from rex.capabilities.registry import (
    Capability,
    CapabilityRegistry,
    procedure_dependency_fingerprint,
)
from rex.identity import validate_user_id
from rex.model_router import ModelRouter, ProviderRouteSelection
from rex.policy import PolicyDecision

from .definition import (
    DEFAULT_AGENT_WALL_SECONDS,
    MAX_AGENT_WALL_SECONDS,
    AgentDefinition,
    validate_agent_id,
)
from .lifecycle import AgentLifecycle

if TYPE_CHECKING:
    from rex.procedural_memory import ProcedureRecord

DEFAULT_AGENT_TOOL_CALLS = 8
MAX_AGENT_TOOL_CALLS = 64
DEFAULT_AGENT_OUTPUT_TOKENS = 256
MAX_AGENT_OUTPUT_TOKENS = 4096
DEFAULT_AGENT_INPUT_TOKENS = 4096
MAX_AGENT_INPUT_TOKENS = 32768
DEFAULT_AGENT_READ_RETRIES = 1
MAX_AGENT_READ_RETRIES = 1
AGENT_RESOURCE_LIMIT_KEYS = frozenset(
    {"max_wall_seconds", "max_tool_calls", "max_tokens", "max_input_tokens"}
)
AGENT_RETRY_LIMIT_KEYS = frozenset({"max_read_retries"})


def _binding_is_valid(binding: Mapping[str, object]) -> bool:
    capability_id = binding.get("capability_id")
    return (
        isinstance(capability_id, str)
        and bool(capability_id)
        and binding.get("effect") in ("allow", "deny")
        and isinstance(binding.get("requires_approval", False), bool)
        and not (binding.keys() - {"capability_id", "effect", "requires_approval"})
    )


def inspect_capability_bindings(definition: AgentDefinition, registry: CapabilityRegistry) -> str:
    """Check reference shape and existence without evaluating execution authority."""
    if any(not _binding_is_valid(binding) for binding in definition.capability_bindings):
        return "invalid_binding"
    if any(
        registry.get(binding["capability_id"]) is None for binding in definition.capability_bindings
    ):
        return "unknown_capability"
    return "resolved"


def inspect_model_policy(definition: AgentDefinition) -> str:
    """Review the allowlist against supported local agent routes without loading models."""
    policy = definition.model_policy
    if not policy:
        return "none"
    if policy.keys() != {"allowed_providers", "allowed_models"}:
        return "invalid_policy"
    providers, models = policy["allowed_providers"], policy["allowed_models"]
    for values in (providers, models):
        if (
            not isinstance(values, list)
            or not values
            or any(
                not isinstance(value, str)
                or not value
                or not value.isprintable()
                or value != value.strip()
                for value in values
            )
        ):
            return "invalid_policy"
    if any(
        not ModelRouter.select_agent_local(provider, models[0], routing_mode="local_only").provider
        for provider in providers
    ):
        return "unsupported_provider"
    return "local_policy"


def _skill_reference(value: str) -> tuple[str, str] | None:
    procedure_id, _, version = value.partition("@")
    if (
        re.fullmatch(r"proc_[0-9a-f]{24}", procedure_id) is None
        or not 1 <= len(version) <= 80
        or not version.isprintable()
        or version != version.strip()
    ):
        return None
    return procedure_id, version


def obsolete_skill_reference_indexes(
    draft: AgentDefinition, *, can_read: Callable[[], bool] | None = None
) -> list[int]:
    """Find malformed or missing exact versions without interpreting current use eligibility."""
    from rex.procedural_memory import ProceduralMemory, ProcedureStoreError

    if not draft.skill_refs or (can_read is not None and not can_read()):
        return []
    try:
        stored = ProceduralMemory().read_private_reference_versions(
            user_id=draft.owner_user_id, can_read=can_read
        )
    except (ProcedureStoreError, OSError, ValueError):
        return []
    if can_read is not None and not can_read():
        return []
    return [
        index
        for index, value in enumerate(draft.skill_refs)
        if _skill_reference(value) not in stored
    ]


def inspect_skill_references(
    draft: AgentDefinition,
    registry: CapabilityRegistry | None = None,
    *,
    can_read: Callable[[], bool] | None = None,
) -> str:
    """Resolve owner-private procedure versions, current dependencies and permissions."""
    status, _ = resolve_skill_references(draft, registry, can_read=can_read)
    return status


def draft_procedure_removal_choice(
    draft: AgentDefinition, name: str, *, can_read: Callable[[], bool]
) -> tuple[str, str] | None:
    """Match one stored link by exact name for an edit that only narrows the draft."""
    from rex.procedural_memory import ProceduralMemory, ProcedureStoreError

    if not draft.skill_refs or not can_read():
        return None
    try:
        stored = ProceduralMemory().read_private_reference_versions(
            user_id=draft.owner_user_id, can_read=can_read, name=name
        )
    except (ProcedureStoreError, OSError, ValueError):
        return None
    matches = [
        (ref, parsed[1])
        for ref in draft.skill_refs
        if (parsed := _skill_reference(ref)) is not None and parsed in stored
    ]
    return matches[0] if len(matches) == 1 and can_read() else None


def draft_procedure_choice(
    draft: AgentDefinition, name: str, *, can_read: Callable[[], bool]
) -> tuple[str, ProcedureRecord] | None:
    """Resolve one eligible procedure to link to the exact draft."""
    from rex.procedural_memory import ProceduralMemory, ProcedureStoreError

    if not can_read():
        return None
    try:
        matches = [
            record
            for record in ProceduralMemory().read_context_entries(
                user_id=draft.owner_user_id, can_read=can_read
            )
            if record.name == name
        ]
    except (ProcedureStoreError, OSError, ValueError):
        return None
    if len(matches) != 1:
        return None
    (record,) = matches
    reference = f"{record.procedure_id}@{record.version}"
    if reference in draft.skill_refs or _skill_reference(reference) is None:
        return None
    _, resolved = resolve_skill_references(
        replace(draft, skill_refs=(reference,)), None, can_read=can_read
    )
    return (reference, record) if resolved == (record,) else None


def resolve_skill_references(
    definition: AgentDefinition,
    registry: CapabilityRegistry | None,
    *,
    can_read: Callable[[], bool] | None = None,
    authorize_dependencies: Callable[[set[str], set[str]], bool] | None = None,
) -> tuple[str, tuple[ProcedureRecord, ...]]:
    """Return exact eligible records under the agent bindings or live runtime overlay."""
    from rex.permissions import get_permissions
    from rex.procedural_memory import ProceduralMemory, ProcedureStoreError

    if not definition.skill_refs:
        return "none", ()
    refs: dict[tuple[str, str], None] = {}
    for ref in definition.skill_refs:
        parsed = _skill_reference(ref)
        if parsed is None:
            return "invalid_reference", ()
        refs[parsed] = None
    memory = ProceduralMemory()

    def read_records() -> dict[tuple[str, str], ProcedureRecord]:
        if can_read is not None and not can_read():
            raise ProcedureStoreError("private procedure access is unavailable")
        return {
            (record.procedure_id, record.version): record
            for record in memory.read_context_entries(
                user_id=definition.owner_user_id, can_read=can_read
            )
            if (record.procedure_id, record.version) in refs
        }

    def dependencies(
        cards_registry: CapabilityRegistry,
    ) -> tuple[set[str], dict[str, Capability]] | None:
        available = cards_registry.procedure_read_dependencies()
        required: set[str] = set()
        used: dict[str, Capability] = {}
        for record in records.values():
            if any(name not in available for name in record.capabilities):
                return None
            cards = [available[name] for name in record.capabilities]
            if procedure_dependency_fingerprint(cards) != record.dependency_fingerprint:
                return None
            required.update(record.required_permissions)
            for card in cards:
                used[card.id] = card
                required.update(card.required_permissions)
        return required, used

    def has_dependency_authority(required: set[str], used: dict[str, Capability]) -> bool:
        if authorize_dependencies is not None:
            return authorize_dependencies(required, set(used))
        for capability in used:
            bindings = _capability_bindings(definition, capability)
            if not bindings or any(rule.get("requires_approval", False) for rule in bindings):
                return False
        return not required or set(get_permissions(definition.owner_user_id)).issuperset(required)

    try:
        records = read_records()
        if refs.keys() != records.keys():
            return "unavailable", ()
        if registry is None:
            from rex.tools.registry import get_default_registry

            registry = get_default_registry().capability_registry
        checked = dependencies(registry)
        if checked is None:
            return "unavailable", ()
        required, used = checked
        if can_read is not None and not can_read():
            return "unavailable", ()
        if not has_dependency_authority(required, used):
            return "unavailable", ()
        # Each lookup can outlast the other authority. Recheck permissions
        # after readback and the exact records again after that permission read.
        if (
            read_records() != records
            or (can_read is not None and not can_read())
            or not has_dependency_authority(required, used)
            or read_records() != records
            or dependencies(registry) != checked
        ):
            return "unavailable", ()
        if can_read is not None and not can_read():
            return "unavailable", ()
    except (ProcedureStoreError, sqlite3.Error, OSError, ValueError):
        return "unavailable", ()
    return "resolved", tuple(records[ref] for ref in refs)


def configured_agent_route(*, fresh: bool = False) -> ProviderRouteSelection:
    """Read the current configuration without loading or contacting a model."""
    from rex.config import load_config

    config = load_config(reload=True) if fresh else load_config()
    if config.llm is None:
        return ProviderRouteSelection("", "")
    return ModelRouter.select_agent_local(
        config.llm.llm_provider.lower(), config.llm_model, routing_mode=config.llm_routing_mode
    )


def allows_agent_route(definition: AgentDefinition, route: ProviderRouteSelection) -> bool:
    """Compare an already validated model policy with one canonical local route."""
    return (
        bool(route.provider)
        and route.provider in definition.model_policy["allowed_providers"]
        and route.model in definition.model_policy["allowed_models"]
    )


def agent_references_resolve(
    definition: AgentDefinition,
    registry: CapabilityRegistry,
    *,
    can_read: Callable[[], bool] | None = None,
    load_route: Callable[[], ProviderRouteSelection] | None = None,
) -> bool:
    return (
        resolve_agent_references(definition, registry, can_read=can_read, load_route=load_route)
        is not None
    )


def resolve_agent_references(
    definition: AgentDefinition,
    registry: CapabilityRegistry,
    *,
    can_read: Callable[[], bool] | None = None,
    load_route: Callable[[], ProviderRouteSelection] | None = None,
) -> tuple[ProcedureRecord, ...] | None:
    """Check the saved policies and resolve private references under current authority."""
    if can_read is not None and not can_read():
        return None
    if not supports_agent_execution_policy(definition):
        return None
    if inspect_capability_bindings(definition, registry) != "resolved" or (
        load_route is not None and can_read is not None and not can_read()
    ):
        return None
    route = load_route() if load_route is not None else None
    # Configuration loading can outlast the visit or a private procedure's grant.
    if can_read is not None and not can_read():
        return None
    status, records = resolve_skill_references(definition, registry, can_read=can_read)
    if (
        status not in {"none", "resolved"}
        or inspect_model_policy(definition) != "local_policy"
        or (load_route is not None and (route is None or not allows_agent_route(definition, route)))
    ):
        return None
    return records


@dataclass(frozen=True, slots=True)
class AgentLimits:
    wall_seconds: int
    max_tool_calls: int
    max_tokens: int
    max_input_tokens: int
    max_read_retries: int


def _resource_limit(policy: Mapping[str, object], key: str, default: int, maximum: int) -> int:
    limit = policy.get(key, default)
    if type(limit) is not int or not 0 <= limit <= maximum:
        raise ValueError("invalid agent resource policy")
    return limit


def private_memory_setting(definition: AgentDefinition) -> bool | None:
    """Return the explicit setting, default off, or None for an unsupported policy."""
    policy = definition.memory_policy
    value = policy.get("read_private_workspace", False)
    if policy.keys() - {"read_private_workspace"} or type(value) is not bool:
        return None
    return value


def delegation_targets(definition: AgentDefinition) -> tuple[str, ...] | None:
    """Return the saved target IDs, or None for an unsupported delegation policy."""
    policy = definition.delegation_policy
    targets = policy.get("allowed_targets", [])
    if policy.keys() - {"allowed_targets"} or not isinstance(targets, list):
        return None
    try:
        return tuple(validate_agent_id(target) for target in targets)
    except ValueError:
        return None


def resolve_agent_limits(definition: AgentDefinition) -> AgentLimits:
    """Use the same supported policy at draft review and runtime admission."""
    resources = definition.resource_policy
    retries = definition.retry_policy
    if (
        resources.keys() - AGENT_RESOURCE_LIMIT_KEYS
        or retries.keys() - AGENT_RETRY_LIMIT_KEYS
        or definition.approval_policy
        or definition.escalation_policy
        or definition.verification_policy
        or definition.audit_policy
        or private_memory_setting(definition) is None
        or delegation_targets(definition) is None
    ):
        raise ValueError("agent execution policy is unsupported")
    return AgentLimits(
        _resource_limit(
            resources, "max_wall_seconds", DEFAULT_AGENT_WALL_SECONDS, MAX_AGENT_WALL_SECONDS
        ),
        _resource_limit(
            resources, "max_tool_calls", DEFAULT_AGENT_TOOL_CALLS, MAX_AGENT_TOOL_CALLS
        ),
        _resource_limit(
            resources, "max_tokens", DEFAULT_AGENT_OUTPUT_TOKENS, MAX_AGENT_OUTPUT_TOKENS
        ),
        _resource_limit(
            resources, "max_input_tokens", DEFAULT_AGENT_INPUT_TOKENS, MAX_AGENT_INPUT_TOKENS
        ),
        _resource_limit(
            retries, "max_read_retries", DEFAULT_AGENT_READ_RETRIES, MAX_AGENT_READ_RETRIES
        ),
    )


def supports_agent_execution_policy(definition: AgentDefinition) -> bool:
    """Use runtime admission rules when projecting eligibility for an agent."""
    try:
        resolve_agent_limits(definition)
    except ValueError:
        return False
    return True


def agent_capability_available(capability: Capability | None) -> bool:
    """Check the current capability's eligibility independently of owner grants."""
    return (
        capability is not None
        and capability.enabled
        and capability.health not in {"unhealthy", "unavailable"}
        and capability.integration_state not in {"unavailable", "unconfigured"}
        and capability.risk != "prohibited"
        and (capability.operation != "read" or capability.read_capable is not False)
        and (capability.operation != "mutation" or capability.write_capable is not False)
    )


def intersect_agent_policy(
    definition: AgentDefinition,
    *,
    principal_user_id: str,
    workspace_scope: str,
    authorized_workspaces: frozenset[str],
    principal_permissions: frozenset[str],
    registry: CapabilityRegistry,
    capability_id: str,
    dispatch_policy: PolicyDecision,
    source_trusted: bool,
) -> PolicyDecision:
    """Apply the agent overlay to current, trusted authorization inputs.

    The caller must supply live workspace and principal grants, registry state,
    source trust and the canonical risk/approval decision. Agent bindings can
    add restrictions. The eventual action dispatcher still enforces its policy.
    """
    principal = validate_user_id(principal_user_id)
    capability = registry.get(capability_id)
    if definition.lifecycle_status is not AgentLifecycle.ACTIVE:
        reason = "agent_inactive"
    elif principal != definition.owner_user_id:
        reason = "agent_owner_mismatch"
    elif (
        workspace_scope != definition.workspace_scope
        or workspace_scope not in authorized_workspaces
    ):
        reason = "agent_workspace_denied"
    elif dispatch_policy.denied or not dispatch_policy.allowed:
        reason = "canonical_policy_denied"
    elif not source_trusted or not agent_capability_available(capability):
        reason = "capability_unavailable"
    elif not registry.is_authorized(capability_id, principal_permissions):
        reason = "principal_permission_denied"
    elif not (bindings := _capability_bindings(definition, capability_id)):
        reason = "agent_binding_denied"
    else:
        return PolicyDecision(
            allowed=True,
            reason="agent_policy_intersection",
            requires_approval=dispatch_policy.requires_approval
            or any(binding.get("requires_approval", False) for binding in bindings),
        )
    return PolicyDecision(allowed=False, denied=True, reason=reason)


def _capability_bindings(
    definition: AgentDefinition, capability_id: str
) -> list[Mapping[str, object]]:
    bindings: list[Mapping[str, object]] = [
        binding
        for binding in definition.capability_bindings
        if binding.get("capability_id") == capability_id
    ]
    if any(not _binding_is_valid(binding) or binding["effect"] != "allow" for binding in bindings):
        return []
    return bindings
