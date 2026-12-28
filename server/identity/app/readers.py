"""The people who read a namespace, as a write drawn from per-item reads counts them
(docs/architecture/labels.md, "Outcomes"): the people granted read on it or on a collection
above it, directly or through a group. A grant that reaches more people than it names
leaves the readers uncounted, and so does a set past `READERS_EXPAND_MAX`. The people
granted a higher role are found the same way (`people_holding`); `holding` answers which
of some people hold a role."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from server.auth import sharing
from server.core.principals import AGENT, EVERYONE, GROUP, PUBLIC, SERVICE_ACCOUNT
from server.identity.store import grants as grants_repo
from server.operations.base import grant_rank

# not a setting: the people one write's outcome checks against its items' lists, a bound on
# the work of one write; past it the readers count as not all admitted
READERS_EXPAND_MAX: Final = 5_000
# Grants whose people no list names: the org, every caller, an agent's end users.
_UNCOUNTED: Final = frozenset({EVERYONE, PUBLIC, "*"})


async def people_reading(org: str, namespace: str) -> frozenset[str] | None:
    """The subjects of the people who read `namespace`: each person granted read on it or
    an ancestor collection, and each member of a group granted read there. Bots and
    service accounts read for no person and are left out. None, so not every reader can
    be checked, for a grant to everyone, the public (on the namespace itself, the one
    collection a public grant opens, `sharing.reach_map`) or an agent, for a group that
    holds a group, and past `READERS_EXPAND_MAX` people. A failed read raises."""
    return await people_holding(org, namespace, "viewer")


async def people_holding(org: str, namespace: str, role: str) -> frozenset[str] | None:
    """The subjects of the people granted `role` (`viewer`, `writer` or `admin`) or above
    on `namespace`, as `people_reading` finds its readers, and None where it answers None,
    for a grant at that rank."""
    wanted = grant_rank(role)
    lineage = (await sharing.tree(org)).lineage(namespace)
    ranks = sharing.reach_map(namespace, await grants_repo.lineage_grants(org, lineage))
    people: set[str] = set()
    groups: list[str] = []
    for subject, rank in ranks.items():
        if rank < wanted:
            continue
        kind = _kind(subject)
        if kind == "uncounted":
            return None
        if kind == "group":
            groups.append(subject)
        elif kind == "person":
            people.add(subject)
    for members in (await sharing.members_by_group(org, groups)).values():
        for member in members:
            kind = _kind(member)
            if kind in ("uncounted", "group"):
                return None
            if kind == "person":
                people.add(member)
    return frozenset(people) if len(people) <= READERS_EXPAND_MAX else None


async def holding(org: str, namespace: str, role: str, people: Iterable[str]) -> frozenset[str]:
    """The people of `people` (subjects) whose grants give them `role` or above on
    `namespace`: their own, their groups' and everyone's, there or on a collection above,
    the public's on the namespace alone and at most viewer (`sharing.reach_map`). Bots,
    service accounts and groups are no person and are left out. A group granted the role
    is asked once which of the people it lists (`sharing.listed_in`), so the reads grow
    with the groups granted, not with the people. A failed read raises."""
    wanted = grant_rank(role)
    lineage = (await sharing.tree(org)).lineage(namespace)
    granted = sharing.reach_map(namespace, await grants_repo.lineage_grants(org, lineage))
    held = {subject.lower() for subject, rank in granted.items() if rank >= wanted}
    persons = [p for p in dict.fromkeys(people) if _kind(p) == "person"]
    if held & _UNCOUNTED:
        return frozenset(persons)
    out = {p for p in persons if p.lower() in held}
    for group in sorted(s for s in held if _kind(s) == "group"):
        rest = [p for p in persons if p not in out]
        if not rest:
            break
        out |= await sharing.listed_in(org, group, rest)
    return frozenset(out)


def _kind(subject: str) -> str:
    """`person`, `group`, `bot` (a service account, which reads for no person) or
    `uncounted` (a grant whose people no list names)."""
    lowered = subject.lower()
    if lowered in _UNCOUNTED or lowered.startswith(AGENT):
        return "uncounted"
    if lowered.startswith(GROUP):
        return "group"
    if lowered.startswith(SERVICE_ACCOUNT):
        return "bot"
    return "person"
