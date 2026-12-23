"""Whether a repository branch takes its trunk's readers (docs/architecture/branch-inheritance.md).

A branch inherits when its `inherits_trunk_access` holds, it is classified as its trunk is,
and its join rule is no stricter than the trunk's. Who reads the trunk then reads the
branch: the gate decides a refused read of the branch again on the trunk. A registry row
written before the column existed is undecided, read as no until the code-repos refresher
gives it `decided_value` once; an operator entry that does not set the key takes
`decided_value` at each read.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

# schemas/migrations/339_branch_inheritance.sql, which adds the column. Readers apply
# inheritance only once every live process runs it (`machines.fleet_at`): an older build
# applies none, which is narrower.
INHERITANCE_MIGRATION: Final = 339
# The column's values: 0 no, 1 yes, 2 undecided (a row an older build wrote).
NO: Final = 0
YES: Final = 1
UNDECIDED: Final = 2

# A join rule's strictness, least first.
_JOIN_RANK: Final[Mapping[str, int]] = {"open": 0, "approval": 1, "closed": 2}

# Why a branch keeps its own readers, as `code.repos` names it. `several_trunks` and
# `newer_trunk` are the entry index's (`repos.entry_index`), never `blocked_by`'s.
Blocked = Literal[
    "",
    "field",
    "undecided",
    "classification",
    "join_policy",
    "unknown",
    "several_trunks",
    "newer_trunk",
]


@dataclass(frozen=True)
class BranchAccess:
    """What decides whether one entry inherits, or is inherited from."""

    # The stored or configured value; None for an undecided registry row, or an operator
    # entry that does not set the key.
    field: bool | None
    classification: str  # "restricted" or "standard" (an org-readable entry is standard)
    join_policy: str | None  # the directory row's effective rule; None when unknown
    configured: bool  # an operator entry, which takes `decided_value` when it sets no key


def field_of(column: int) -> bool | None:
    """The column's value as a field: None for undecided."""
    return None if column == UNDECIDED else column == YES


def stricter(branch_policy: str, trunk_policy: str) -> bool:
    """Whether a branch's join rule admits fewer readers than its trunk's."""
    return _JOIN_RANK[branch_policy] > _JOIN_RANK[trunk_policy]


def decided_value(branch: BranchAccess, trunk: BranchAccess) -> bool:
    """The value an undecided branch is given: no on a restricted repository, under a
    stricter join rule, or where either rule is unknown."""
    if "restricted" in (branch.classification, trunk.classification):
        return False
    if branch.join_policy is None or trunk.join_policy is None:
        return False
    return not stricter(branch.join_policy, trunk.join_policy)


def blocked_by(branch: BranchAccess, trunk: BranchAccess) -> Blocked:
    """Why `branch` does not take `trunk`'s readers; '' when it does. A reason only a
    maintainer's value lifts (`field`) is named only when nothing else blocks."""
    if branch.classification != trunk.classification:
        return "classification"
    if branch.join_policy is None or trunk.join_policy is None:
        return "unknown"
    if stricter(branch.join_policy, trunk.join_policy):
        return "join_policy"
    if branch.field is None and not branch.configured:
        return "undecided"
    field = branch.field if branch.field is not None else decided_value(branch, trunk)
    return "" if field else "field"


def inherits(branch: BranchAccess, trunk: BranchAccess) -> bool:
    """Whether `branch` takes `trunk`'s readers."""
    return not blocked_by(branch, trunk)
