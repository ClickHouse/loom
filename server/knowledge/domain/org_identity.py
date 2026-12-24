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
ORG_IDENTITY_MIGRATION: Final = 401

# A directory person's states (`loom.org_identity_people.state`).
ACTIVE: Final = "active"
DEACTIVATED: Final = "deactivated"
REMOVED: Final = "removed"
ERASED: Final = "erased"
# The version an `erased` row is written at, so no turn row, written at the column's
# time-based default, replaces it whatever order the two arrive in.
TOP_VERSION: Final = 2**64 - 1

# not a setting: the rows one retirement or flattening statement reads or writes
PAGE: Final = 1000
# not a setting: the walks one pass of `cut_edges` runs together, as the bits of an integer
WALKS_PER_PASS: Final = 1024


def address_hash(org: str, address: str) -> str:
    """How an address is kept: the hash the erasure keep-out entries use, so the two lists
    are compared by equality. ValueError for a blank address."""
    return person_hash(org, "email", address)


Key = tuple[str, int]


def heights(edges: Mapping[str, Sequence[str]], max_depth: int) -> dict[str, int]:
    """Each group of `edges` with the longest run of held groups below it, at most
    `max_depth + 1`, which also stands for a group that reaches a cycle. A group within
    `max_depth` reaches every group below it within the bound and closes no cycle, so its
    walk cuts nothing. A held group `edges` does not name is one level that holds nothing
    more. One depth-first walk, each edge once."""
    deep = max_depth + 1
    out: dict[str, int] = {}
    path: dict[str, int] = {}  # the groups on the walk's path, each with its height so far
    for start in edges:
        if start in out:
            continue
        path[start] = 0
        stack = [(start, iter(edges[start]))]
        while stack:
            group, below = stack[-1]
            for child in below:
                if child in path:
                    path[group] = deep
                elif child in out:
                    path[group] = max(path[group], min(deep, out[child] + 1))
                elif child in edges:
                    path[child] = 0
                    stack.append((child, iter(edges[child])))
                    break
                else:
                    path[group] = max(path[group], 1)
            else:
                stack.pop()
                out[group] = height = path.pop(group)
                if stack:
                    above = stack[-1][0]
                    path[above] = max(path[above], min(deep, height + 1))
    return out


@dataclass(frozen=True)
class Nesting:
    """The groups a turn listed, each with the groups it holds, walked at most `max_depth`
    levels down, so that each group's members are joined once.

    A walk of a group `d` levels down holds its own members and those of the walk of each
    group it holds `d - 1` levels down; a walk 0 levels down holds its own alone. Its
    members are those of the groups at most `d` levels below it. A walk is named by a
    `Key`, (group, levels): a group whose height (`heights`) is within the levels left has
    one walk at every depth that reaches it, keyed by its height, so a group many groups
    hold is joined once. Only a group past the bound or reaching a cycle has a walk per
    depth."""

    edges: Mapping[str, Sequence[str]]
    max_depth: int
    height: Mapping[str, int]

    @classmethod
    def of(cls, edges: Mapping[str, Sequence[str]], max_depth: int) -> Nesting:
        return cls(edges, max_depth, heights(edges, max_depth))

    def key(self, group: str, depth: int) -> Key:
        return group, min(depth, self.height[group])

    def root(self, group: str) -> Key:
        """The walk that is the group's own flattened membership."""
        return self.key(group, self.max_depth)

    def held(self, key: Key) -> list[Key]:
        """The walks whose members join `key`'s: each group it holds, a level down. A held
        group the turn did not list adds none."""
        group, depth = key
        if not depth:
            return []
        return [self.key(child, depth - 1) for child in self.edges[group] if child in self.edges]

    def order(self, roots: Iterable[str]) -> list[Key]:
        """The walks of `roots` and every walk they join, each once and after the walks it
        joins."""
        seen: set[Key] = set()
        out: list[Key] = []
        for root in roots:
            start = self.root(root)
            if start in seen:
                continue
            seen.add(start)
            stack = [(start, iter(self.held(start)))]
            while stack:
                key, below = stack[-1]
                for child in below:
                    if child not in seen:
                        seen.add(child)
                        stack.append((child, iter(self.held(child))))
                        break
                else:
                    stack.pop()
                    out.append(key)
        return out


def cut_edges(nesting: Nesting) -> tuple[int, int]:
    """The edges between the groups a turn listed that its walks cut, each counted once
    however many walks cut it: (depth cuts, cycle cuts).

    A depth cut is an edge from a group exactly `max_depth` levels below some group, by
    its shortest path, to one that group reaches by no path within the bound: that group's
    walk stops before the edge, so members reached only through it are not that group's.
    Only a group whose height passes the bound can cut one, so only those groups' walks
    run, breadth first, `WALKS_PER_PASS` at a time and together: each group reached
    carries the walks that reached it as the bits of one integer, and each edge is
    followed at most once per level of a pass, however many of its walks cross it.

    A cycle cut is an edge back to a group on a depth-first walk's path, one for each
    cycle that walk breaks. An edge to a group the turn did not list cuts no member and is
    not counted."""
    edges, bound = nesting.edges, nesting.max_depth
    deep = [group for group, height in nesting.height.items() if height > bound]
    cut: set[tuple[str, str]] = set()
    for at in range(0, len(deep), WALKS_PER_PASS):
        # Each group with the pass's walks that first reached it at the last level
        # (`fresh`), and with those that reached it at any level so far (`reached`).
        fresh = {group: 1 << i for i, group in enumerate(deep[at : at + WALKS_PER_PASS])}
        reached = dict(fresh)
        for _ in range(bound):
            ahead: dict[str, int] = {}
            for group, walks in fresh.items():
                for child in edges[group]:
                    if child in edges:
                        ahead[child] = ahead.get(child, 0) | walks
            fresh = {}
            for child, walks in ahead.items():
                if new := walks & ~reached.get(child, 0):
                    fresh[child] = new
                    reached[child] = reached.get(child, 0) | new
        cut.update(
            (group, child)
            for group, walks in fresh.items()
            for child in edges[group]
            if child in edges and walks & ~reached.get(child, 0)
        )
    return len(cut), _back_edges(edges)


def _back_edges(edges: Mapping[str, Sequence[str]]) -> int:
    """The edges back to a group on a depth-first walk's path over `edges`, each once."""
    count = 0
    on_path: set[str] = set()
    done: set[str] = set()
    for start in edges:
        if start in done:
            continue
        done.add(start)
        on_path.add(start)
        stack = [(start, iter(edges[start]))]
        while stack:
            group, below = stack[-1]
            for child in below:
                if child in on_path:
                    count += 1
                elif child in edges and child not in done:
                    done.add(child)
                    on_path.add(child)
                    stack.append((child, iter(edges[child])))
                    break
            else:
                stack.pop()
                on_path.discard(group)
    return count


def join_members(
    own: Collection[str] | None, held: Iterable[frozenset[str]], bound: int
) -> frozenset[str] | None:
    """A walk's members: its group's `own` members and those of each walk it holds. None
    when the group's own members were not stored whole (`own` None) or past `bound`
    members: such a group admits nobody, as one sent incomplete does."""
    if own is None:
        return None
    out = set(own)
    for members in held:
        out |= members
        if len(out) > bound:
            return None
    return None if len(out) > bound else frozenset(out)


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
    "ORG_IDENTITY_MIGRATION",
    "ORG_NAMESPACE",
    "ORG_SOURCE_ID",
    "ORG_SOURCE_NAME",
    "PAGE",
    "REMOVED",
    "TOP_VERSION",
    "WALKS_PER_PASS",
    "Key",
    "Nesting",
    "SourceKey",
    "Triple",
    "address_hash",
    "as_declared",
    "cut_edges",
    "evidence_routes",
    "heights",
    "join_members",
]
