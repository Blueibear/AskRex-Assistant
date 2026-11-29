"""Narrow canonical tool decisions for authenticated agent invocations."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from rex.capabilities.registry import CapabilityRegistry, procedure_dependency_fingerprint
from rex.identity import validate_user_id
from rex.model_router import ModelRouter, ProviderRouteSelection
from rex.policy import PolicyDecision

from .definition import DEFAULT_AGENT_WALL_SECONDS, MAX_AGENT_WALL_SECONDS, AgentDefinition
from .lifecycle import AgentLifecycle

DEFAULT_AGENT_TOOL_CALLS = 8
MAX_AGENT_TOOL_CALLS = 64
DEFAULT_AGENT_OUTPUT_TOKENS = 256
MAX_AGENT_OUTPUT_TOKENS = 4096
DEFAULT_AGENT_INPUT_TOKENS = 4096
MAX_AGENT_INPUT_TOKENS = 32768
DEFAULT_AGENT_READ_RETRIES = 1
MAX_AGENT_READ_RETRIES = 1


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


def inspect_skill_references(
    draft: AgentDefinition, registry: CapabilityRegistry | None = None
) -> str:
    """Resolve owner-private procedure versions, current dependencies and permissions."""
    from rex.permissions import get_permissions
    from rex.procedural_memory import ProceduralMemory, ProcedureRecord, ProcedureStoreError

    if not draft.skill_refs:
        return "none"
    refs = set()
    for ref in draft.skill_refs:
        procedure_id, _, version = ref.partition("@")
        if (
            re.fullmatch(r"proc_[0-9a-f]{24}", procedure_id) is None
            or not 1 <= len(version) <= 80
            or not version.isprintable()
            or version != version.strip()
        ):
            return "invalid_reference"
        refs.add((procedure_id, version))
    memory = ProceduralMemory()

    def read_records() -> dict[tuple[str, str], ProcedureRecord]:
        return {
            (record.procedure_id, record.version): record
            for record in memory.read_context_entries(user_id=draft.owner_user_id)
            if (record.procedure_id, record.version) in refs
        }

    def required_permissions(cards_registry: CapabilityRegistry) -> set[str] | None:
        available = cards_registry.procedure_read_dependencies()
        required: set[str] = set()
        for record in records.values():
            if any(name not in available for name in record.capabilities):
                return None
            cards = [available[name] for name in record.capabilities]
            if procedure_dependency_fingerprint(cards) != record.dependency_fingerprint:
                return None
            required.update(record.required_permissions)
            for card in cards:
                required.update(card.required_permissions)
        return required

    try:
        records = read_records()
        if refs != records.keys():
            return "unavailable"
        if registry is None:
            from rex.tools.registry import get_default_registry

            registry = get_default_registry().capability_registry
        required = required_permissions(registry)
        if required is None:
            return "unavailable"
        if required:
            granted = set(get_permissions(draft.owner_user_id))
            if not granted.issuperset(required) or read_records() != records:
                return "unavailable"
            # Permission storage I/O can overlap retirement of a capability.
            if required_permissions(registry) != required:
                return "unavailable"
    except (ProcedureStoreError, sqlite3.Error, OSError, ValueError):
        return "unavailable"
    return "resolved"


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


def agent_references_resolve(definition: AgentDefinition, registry: CapabilityRegistry) -> bool:
    try:
        resolve_agent_limits(definition)
    except ValueError:
        return False
    return (
        inspect_capability_bindings(definition, registry) == "resolved"
        and inspect_skill_references(definition, registry) in {"none", "resolved"}
        and inspect_model_policy(definition) == "local_policy"
    )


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


def resolve_agent_limits(definition: AgentDefinition) -> AgentLimits:
    """Use the same supported policy at draft review and runtime admission."""
    resources = definition.resource_policy
    retries = definition.retry_policy
    if (
        resources.keys() - {"max_wall_seconds", "max_tool_calls", "max_tokens", "max_input_tokens"}
        or retries.keys() - {"max_read_retries"}
        or definition.approval_policy
        or definition.verification_policy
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
    bindings = [
        binding
        for binding in definition.capability_bindings
        if binding.get("capability_id") == capability_id
    ]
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
    elif (
        capability is None
        or not capability.enabled
        or capability.health in {"unhealthy", "unavailable"}
        or capability.integration_state in {"unavailable", "unconfigured"}
        or capability.risk == "prohibited"
        or not source_trusted
        or (capability.operation == "read" and capability.read_capable is False)
        or (capability.operation == "mutation" and capability.write_capable is False)
    ):
        reason = "capability_unavailable"
    elif not registry.is_authorized(capability_id, principal_permissions):
        reason = "principal_permission_denied"
    elif not bindings or any(
        not _binding_is_valid(binding) or binding["effect"] != "allow" for binding in bindings
    ):
        reason = "agent_binding_denied"
    else:
        return PolicyDecision(
            allowed=True,
            reason="agent_policy_intersection",
            requires_approval=dispatch_policy.requires_approval
            or any(binding.get("requires_approval", False) for binding in bindings),
        )
    return PolicyDecision(allowed=False, denied=True, reason=reason)
