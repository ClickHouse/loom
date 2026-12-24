"""The org identity source's pure parts: the keys its rows are written under, the states of
a directory person, the flattening of nested groups and the hash a person's address is
kept as. No I/O.

An org admin designates one assigned source, with its identity stream on, as the org's
identity source (`server.knowledge.app.org_identity`). Its turns write, under the org's
key (namespace '' in `loom.knowledge_group_members`), each group's own members
(`DIRECT_SOURCE_ID`) and, at a turn's end, each group's members flattened through the
groups it holds (`ORG_SOURCE_ID`), which a group entry of a source declaring
`group_evidence: org` reads.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.erasure.domain.person_hash import person_hash
from server.knowledge.domain.group_cap import CAP_GROUP

# The rows of the org identity source in `loom.knowledge_group_members`: org scope, no
# namespace. The flattened memberships, which group entries read, and each group's own
# members, which only the flattening reads.
ORG_NAMESPACE: Final = ""
ORG_SOURCE_ID: Final = "org-identity"
DIRECT_SOURCE_ID: Final = "org-identity-direct"
# The `name` column of those rows.
ORG_SOURCE_NAME: Final = "org-identity"
# The migration whose build reads the org identity rows and the option: nothing designates
# a source, so no turn writes them, until every live process runs it.
ORG_IDENTITY_MIGRATION: Final = 398

# A directory person's states (`loom.org_identity_people.state`).
ACTIVE: Final = "active"
DEACTIVATED: Final = "deactivated"
REMOVED: Final = "removed"
ERASED: Final = "erased"
PEOPLE_STATES: Final = (ACTIVE, DEACTIVATED, REMOVED, ERASED)
# The version an `erased` row is written at, so no turn row, written at the column's
# time-based default, replaces it whatever order the two arrive in.
TOP_VERSION: Final = 2**64 - 1

# not a setting: the rows one retirement or flattening statement reads or writes
PAGE: Final = 1000
# not a setting: the ids of the groups one group holds that a turn stores
MEMBER_GROUPS_MAX: Final = 1000


def address_hash(org: str, address: str) -> str:
    """How an address is kept: the hash the erasure keep-out entries use, so the two lists
    are compared by equality. ValueError for a blank address."""
    return person_hash(org, "email", address)


@dataclass(frozen=True)
class Flat:
    """One group flattened: the groups whose own members are its members (itself first,
    then each group it holds within the depth bound), and the edges the walk cut."""

    groups: tuple[str, ...]
    # Edges from a group at the depth bound to a group not yet reached: the members only
    # that path reaches are not this group's.
    depth_cut: int = 0
    # Edges back to a group on the path that reached their start: a cycle, walked once.
    cycle_cut: int = 0


def _on_path(parent: Mapping[str, str | None], start: str, target: str) -> bool:
    """Whether `target` is `start` or one of the groups the walk passed to reach it."""
    at: str | None = start
    while at is not None:
        if at == target:
            return True
        at = parent[at]
    return False


def flatten(edges: Mapping[str, Sequence[str]], root: str, max_depth: int) -> Flat:
    """The groups `root` holds, walked breadth first through `edges` (a group's id to the
    ids of the groups it holds) at most `max_depth` levels down. A group reached twice
    counts once; an edge back to a group on its own path is a cycle, cut and counted; an
    edge from a group `max_depth` levels down to a group not yet reached is cut and
    counted. A held group `edges` does not name holds nothing more."""
    parent: dict[str, str | None] = {root: None}
    order = [root]
    depth_cut = cycle_cut = 0
    frontier: deque[str] = deque([root])
    for depth in range(max_depth + 1):
        if not frontier:
            break
        nxt: deque[str] = deque()
        for group in frontier:
            for child in edges.get(group, ()):
                if child in parent:
                    cycle_cut += _on_path(parent, group, child)
                elif depth == max_depth:
                    depth_cut += 1
                else:
                    parent[child] = group
                    order.append(child)
                    nxt.append(child)
        frontier = nxt
    return Flat(tuple(order), depth_cut, cycle_cut)


def flatten_all(
    edges: Mapping[str, Sequence[str]], roots: Iterable[str], max_depth: int
) -> dict[str, Flat]:
    """`flatten` of each of `roots`."""
    return {root: flatten(edges, root, max_depth) for root in roots}


def union_members(
    flat: Flat, members: Mapping[str, Sequence[str] | None], bound: int
) -> list[str] | None:
    """The members of a flattened group: the union of its groups' own `members`, sorted.
    None when one of them is stored with no member for want of a whole read (a None in
    `members`) or when more than `bound` would be named: such a group admits nobody, as one
    sent incomplete does. A group `members` does not hold adds none."""
    out: set[str] = set()
    for group in flat.groups:
        if group not in members:
            continue
        own = members[group]
        if own is None:
            return None
        out.update(own)
        if len(out) > bound:
            return None
    return sorted(out)


SourceKey = tuple[str, str]
Triple = tuple[str, str, str]


def evidence_routes(
    wanted: Iterable[Triple],
    authoritative: Collection[SourceKey],
    by_email: Mapping[str, Collection[str]],
) -> dict[str, set[Triple]]:
    """For a read of the `wanted` (mirror, source id, group entry) triples of sources that
    declare `group_evidence: org`, the org identity groups to read, each with the triples
    it stands for: an entry matches the directory group of its stable id, and, for a
    source in `authoritative`, each directory group `by_email` (an address to the ids of
    the groups it is an address of) names for it."""
    out: dict[str, set[Triple]] = {}
    for triple in wanted:
        mirror, source, entry = triple
        out.setdefault(entry, set()).add(triple)
        if (mirror, source) in authoritative:
            for group_id in by_email.get(entry, ()):
                out.setdefault(group_id, set()).add(triple)
    return out


def as_declared(
    rows: Iterable[Mapping[str, Any]],
    routes: Mapping[str, Collection[Triple]],
    declaring: Iterable[SourceKey],
) -> list[dict[str, Any]]:
    """`rows`, membership rows read together, with each org identity row re-keyed as the
    rows of the sources that read it: a group's row once for each triple `routes` names for
    it, and the over-cap row once for each of `declaring`, so a source's group entries are
    judged with the org identity source's cap. Every other row as it is."""
    keys = sorted(set(declaring))
    out: list[dict[str, Any]] = []
    for row in rows:
        if (row["namespace"], row["source_id"]) != (ORG_NAMESPACE, ORG_SOURCE_ID):
            out.append(dict(row))
        elif row["group"] == CAP_GROUP:
            out.extend({**row, "namespace": m, "source_id": s} for m, s in keys)
        else:
            out.extend(
                {**row, "namespace": m, "source_id": s, "group": entry}
                for m, s, entry in sorted(routes.get(row["group"], ()))
            )
    return out


__all__ = [
    "ACTIVE",
    "DEACTIVATED",
    "DIRECT_SOURCE_ID",
    "ERASED",
    "MEMBER_GROUPS_MAX",
    "ORG_IDENTITY_MIGRATION",
    "ORG_NAMESPACE",
    "ORG_SOURCE_ID",
    "ORG_SOURCE_NAME",
    "PAGE",
    "PEOPLE_STATES",
    "REMOVED",
    "TOP_VERSION",
    "Flat",
    "SourceKey",
    "Triple",
    "address_hash",
    "as_declared",
    "evidence_routes",
    "flatten",
    "flatten_all",
    "union_members",
]
