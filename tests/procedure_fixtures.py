"""Seed procedural records used by tests of existing storage and context behavior."""

from rex.actions.lifecycle import ActionLifecycleSnapshot, ActionState
from rex.procedural_memory import (
    ProceduralMemory,
    ProcedureDefinition,
    ProcedurePromotionError,
    ProcedureRecord,
    ProcedureScope,
)


def seed_verified_procedure(
    memory: ProceduralMemory,
    outcome: ActionLifecycleSnapshot,
    definition: ProcedureDefinition,
    *,
    owner_id: str,
    scope: ProcedureScope,
) -> ProcedureRecord:
    if outcome.state is not ActionState.VERIFIED:
        raise ProcedurePromotionError(
            "only verified action/workflow outcomes can become procedures"
        )
    return memory._promote(
        outcome.correlation,
        definition,
        owner=owner_id,
        procedure_scope=scope,
        verified_at=memory._now(),
    )
