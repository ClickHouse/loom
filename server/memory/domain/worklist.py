"""The kinds of live memory row that wait for a person's decision, in the order a
worklist lists them, and what one worklist read found."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Kind:
    kind: str
    # Why a row of this kind waits.
    reason: str
    # The op that settles a row of this kind, and the role it takes.
    settle_op: str
    settle_role: str


# One entry per kind; `server.memory.store.worklist.KIND_SQL` holds each kind's predicate
# under the same name, in the same order.
KINDS: tuple[Kind, ...] = (
    Kind(
        kind="conflict",
        reason=(
            "The row contradicts another live row of the namespace; both stay marked as "
            "conflicted until a person settles the pair."
        ),
        settle_op="conflicts.resolve",
        settle_role="admin",
    ),
    Kind(
        kind="proposal",
        reason=(
            "The row was written as a proposal and waits for a person to accept or reject "
            "it. Its served count holds the reads of every live copy of its key; 0 means "
            "no read returned the key, and a read returns a proposal only when it asks for "
            "proposals."
        ),
        settle_op="memory.proposal_decide",
        settle_role="admin",
    ),
)

# What the served count holds, said once on every answer.
SERVED_COVERS = (
    "The served count holds retrieval reads by a named agent or consumer; it leaves out "
    "key lookups, dashboard and assistant reads, evaluation reads, benchmark runs and "
    "reads that name neither an agent nor a consumer."
)


@dataclass(frozen=True)
class Listed:
    """One waiting row under one kind, with its key's served reads over the window and
    the row's own all-time usage totals."""

    kind: str
    memory_key: str
    memory_id: str
    version: int
    agent: str
    user_id: str
    session_id: str
    source_class: str
    sensitivity: str
    updated_at: datetime
    served_count: int
    served_agents: int
    last_served_at: datetime | None
    used_count: int
    harm_count: int


@dataclass(frozen=True)
class Waiting:
    """One worklist read: each kind's whole count, the rows listed under the limit in
    kind order, and whether the namespace recorded a served read in the window."""

    totals: dict[str, int]
    items: list[Listed] = field(default_factory=list)
    served_recorded: bool = False
