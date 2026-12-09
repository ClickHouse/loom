"""The kinds of thing that wait for a person's decision, in the order a worklist lists
them, and what one worklist read found."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

# The roles a kind may be listed at, lowest first; a caller lists a kind whose role is
# not above its own.
LISTING_ROLES: tuple[str, ...] = ("viewer", "writer", "admin")


@dataclass(frozen=True)
class Kind:
    kind: str
    # Why a row of this kind waits.
    reason: str
    # The op that settles a row of this kind, and the role it takes.
    settle_op: str
    settle_role: str
    # True for a kind of live memory rows, which the ranking statement lists; a kind
    # that is not one is read by its lister (`server.memory.app.worklist.LISTERS`).
    row: bool = True
    # The lowest role that may list the kind: one of `LISTING_ROLES`.
    listing_role: str = "viewer"
    # Raised when the kind's predicate changes. Not on the wire.
    rule_version: int = 1


# Who else settles a kind whose settling op the owner rule lists (`agents.OWNER_OPS`):
# the agent is admitted by that rule, not by a role, so `settle_role` does not name it.
OWNER_SETTLES = "in an agent's own namespace that agent settles it too"

# One entry per kind, in the order every answer keeps: what is served wrong first, then
# what waits unserved. `server.memory.store.worklist.KIND_SQL` holds the predicate of
# each `row` kind under the same name, in the same order.
KINDS: tuple[Kind, ...] = (
    Kind(
        kind="conflict",
        reason=(
            "The row contradicts another live row of the namespace; both stay marked as "
            "conflicted until the pair is settled. An admin of the namespace settles it; "
            f"{OWNER_SETTLES}."
        ),
        settle_op="conflicts.resolve",
        settle_role="admin",
    ),
    Kind(
        kind="definition_dispute",
        reason=(
            "Two or more current definitions of one name in the namespace disagree and "
            "none is preferred, so a reader is served one of them or told to ask. A writer "
            "revises the definition that is wrong; an admin can instead record that both "
            "apply."
        ),
        settle_op="memory.update_by_id",
        settle_role="writer",
        row=False,
    ),
    Kind(
        kind="report",
        reason=(
            "Someone reported that knowledge is missing, incorrect or outdated, and the "
            "report is open, taken or waits for evidence. A namespace admin takes it, then "
            "resolves it with the revision that corrected the target or dismisses it with "
            "a reason."
        ),
        settle_op="knowledge.reports.update",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind="stale_verification",
        reason=(
            "The row's verification went stale: its content changed after someone "
            "verified it, or its stored content hash cannot confirm the verification. "
            "Verifying it again stands behind the content as it is, and revoking "
            "withdraws the verification."
        ),
        settle_op="memory.verify",
        settle_role="writer",
    ),
    Kind(
        kind="review",
        reason=(
            "The item is under stewardship and its review needs a person: no review is "
            "recorded, the content changed since the last one, the last one asked for a "
            "correction or for evidence, the review ran out, or the item is unavailable. A "
            "signed-in person who can write the namespace records a review; an agent's "
            "token cannot. An unavailable item leaves the list when it is live again or an "
            "admin ends its stewardship."
        ),
        settle_op="stewardship.review",
        settle_role="writer",
        row=False,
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
    Kind(
        kind="skill_draft",
        reason=(
            "A saved revision of one of the namespace's skills is a draft: no reader is "
            "served it until an admin publishes it or sends it back."
        ),
        settle_op="skill.decide",
        settle_role="admin",
        row=False,
        listing_role="writer",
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
    # Who verified the row and when, under any kind: '' and None when nobody did.
    verified_by: str
    verified_at: datetime | None
    served_count: int
    served_agents: int
    last_served_at: datetime | None
    used_count: int
    harm_count: int


@dataclass(frozen=True)
class Entry:
    """One waiting thing that is not a memory row. It holds no count and no value or
    text of the thing it names."""

    kind: str
    # What waits: `memory`, `document`, `definition`, `skill`, `report` or `correction`.
    target_kind: str
    target_key: str
    # '-' when the target has no agent.
    agent: str
    # The id the settling op takes; '' when the target is the address.
    ref: str
    # The revision that waits, for a target with numbered revisions; never a memory
    # version.
    revision: int | None
    # The kind's own state word.
    state: str
    # The short name a list shows.
    label: str
    waiting_since: datetime


@dataclass(frozen=True)
class NotListed:
    """A kind that was not read for the caller: it has no total."""

    kind: str
    # `role`: the kind's listing role is above the caller's. `unavailable`: its read
    # failed.
    cause: str
    listing_role: str
    # The error code of a failed read; '' when the cause is the role.
    code: str


@dataclass(frozen=True)
class Caller:
    """Who reads the worklist: the highest of `LISTING_ROLES` the caller holds on the
    namespace, and the token's subject."""

    role: str
    subject: str


def may_list(kind: Kind, caller: Caller) -> bool:
    """Whether the caller's role reaches the kind's listing role."""
    return LISTING_ROLES.index(caller.role) >= LISTING_ROLES.index(kind.listing_role)


@dataclass(frozen=True)
class Counted:
    """One kind read for the caller, with its whole count. `capped`: the read stopped
    at a scan cap, so `total` is a floor."""

    kind: Kind
    total: int
    capped: bool


@dataclass(frozen=True)
class Waiting:
    """One worklist read: the kinds read for the caller in table order, the memory rows
    and the other entries listed under the limit in that order, the kinds that were not
    read, the kind names the call gave that the table does not hold, and whether the
    namespace recorded a served read in the window."""

    kinds: list[Counted]
    items: list[Listed]
    entries: list[Entry]
    not_listed: list[NotListed]
    unknown_kinds: list[str]
    served_recorded: bool
