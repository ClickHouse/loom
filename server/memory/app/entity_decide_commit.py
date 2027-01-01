"""How `entity.decide` commits, on stored names and on entity addresses alike: the audit
row, strictly and before anything is written, then the writes, whose failure answers 503
with `outcome_unknown`. A decision's id is deterministic (`entity_identity.decision_id`),
so a retry with the same input writes the same rows."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Final

from server.core.errors import BackendUnavailableError
from server.memory.api.models_entity import EntityDecideInput
from server.memory.app.provenance import label_actor
from server.observability import audit

OP: Final = "entity.decide"
# not a setting: a quarter of the read-your-writes window, so the rows land well inside it
DECIDE_INSERT_S: Final = 5.0


async def audit_first(input: EntityDecideInput, **subject: str) -> None:
    """The op's audit row, its subject the input and `subject`: 503 when it cannot be
    written, and nothing was decided."""
    try:
        await audit.emit_strict(
            OP,
            org=input.org,
            namespace=input.namespace,
            actor=label_actor(),
            subject={**audit.input_subject(input), **subject},
        )
    except Exception as e:  # a decision must not land without its record
        raise BackendUnavailableError(
            "the decision could not be recorded; nothing was decided, retry", operation=OP
        ) from e


async def landed[T](write: Callable[[], Awaitable[T]]) -> T:
    """`write()`, whose failure answers 503 with `outcome_unknown`: some of its rows may
    have landed, and a retry writes the same ones."""
    try:
        return await write()
    except Exception as e:  # a retry writes the same decision: its id is deterministic
        raise BackendUnavailableError(
            "the decision may not be recorded; retry, which writes the same decision",
            operation=OP,
            outcome_unknown=True,
        ) from e


__all__ = ["DECIDE_INSERT_S", "OP", "audit_first", "landed"]
