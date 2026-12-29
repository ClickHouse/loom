"""Who reads what a collection holds: the people its live grants, and those of the
collections above it, admit, each group expanded through its directory members.

A collection-wide source's acknowledgement records this count, and a grant that adds a
person to it renews the acknowledgement first (`server.knowledge.app.collection_wide_ack`).
Only people count: an agent, a service account and a token's own claims read no
acknowledgement. A grant counts as `sharing.reach_map` reads it: one whose role ranks no
read admits no one, and a `public` grant opens only the collection it names, past any
count, which the answer says apart, and opens nothing while the org's public grants are
off (`server.core.public_grants`). A grant to `everyone` counts every person who holds a
live grant anywhere in the org, read as their number and as which of the people the
grants name are among them, never as the org's list.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence, Set
from dataclasses import dataclass

from server.auth import sharing
from server.auth.bot_flags import is_person_subject
from server.auth.context import current_auth
from server.core import public_grants
from server.core.principals import EVERYONE, ORG_WIDE, PUBLIC, is_public
from server.identity.store import grants as grants_repo
from server.operations.base import Role

# A live grant as `grants_on` reads it: (namespace, subject, rank).
Grant = tuple[str, str, int]


@dataclass(frozen=True)
class Readers:
    """The people a place's grants admit, lower-cased: those the grants name, a person or
    a group's member (`people`), and while `everyone` is granted on its lineage
    (`org_wide`) every other person granted in the org, whom `others` counts; and whether
    a `public` grant on the place itself opens it past them, which none does while the
    org's public grants are off."""

    people: frozenset[str]
    public: bool = False
    org_wide: bool = False
    others: int = 0

    @property
    def count(self) -> int:
        return len(self.people) + self.others

    def reads_any(self, people: Set[str]) -> bool:
        """Whether any of `people`, as `Widened.added` names them, reads here."""
        return not self.people.isdisjoint(people) or (self.org_wide and EVERYONE in people)


@dataclass(frozen=True)
class Widened:
    """A place's readers before a grant and after it, and the people it adds (`added`):
    `everyone` among them stands for the people of the org no grant on the place names,
    whom a grant to `everyone` adds."""

    before: Readers
    after: Readers
    added: frozenset[str]


async def lineage(org: str, namespace: str) -> list[str]:
    """`namespace` and, for a collection, the collections above it, nearest first."""
    if not sharing.is_collection(namespace):
        return [namespace]
    return (await sharing.tree(org)).lineage(namespace)


async def below(org: str, namespace: str) -> list[str]:
    """`namespace` and, for a collection, every collection under it."""
    if not sharing.is_collection(namespace):
        return [namespace]
    return [namespace, *(await sharing.tree(org)).below(namespace)]


async def readers(org: str, namespace: str) -> Readers:
    """The readers of `namespace` through the live grants on its lineage, read past every
    write a replica acknowledged."""
    return (await readers_in(org, [namespace]))[namespace]


async def readers_in(
    org: str, namespaces: Sequence[str], *, grants_read: Sequence[Grant] | None = None
) -> dict[str, Readers]:
    """`readers` of each of `namespaces`, in the reads of one `widened_in`."""
    found = await widened_in(org, namespaces, (), grants_read=grants_read)
    return {ns: w.before for ns, w in found.items()}


async def widened_in(
    org: str,
    namespaces: Sequence[str],
    adding: Sequence[str],
    *,
    grants_read: Sequence[Grant] | None = None,
) -> dict[str, Widened]:
    """The readers of each of `namespaces` before and after `adding` is granted there, and
    the people that adds: one read of the grants on every lineage, or `grants_read` when
    the caller read them already (`grants_on`), the members of every group named read once
    and, when either grants `everyone`, one count of the org's people. `adding` holds no
    `public` grant, whose reach no count states."""
    lines = {ns: await lineage(org, ns) for ns in namespaces}
    grants = (
        grants_read
        if grants_read is not None
        else await grants_on(org, [place for line in lines.values() for place in line])
    )
    held = {
        ns: {s.strip().lower() for s in sharing.reach_map(ns, [g for g in grants if g[0] in line])}
        for ns, line in lines.items()
    }
    # Read only where a lineage holds `public`, so the switch costs a place without one no read.
    public_serves = any(PUBLIC in s for s in held.values()) and await public_grants.serves(org)
    added = {s.strip().lower() for s in adding}
    subjects_named = added.union(*held.values())
    members = await sharing.members_by_group(org, subjects_named)

    def named(subjects: set[str]) -> frozenset[str]:
        people = {s for s in subjects if is_person_subject(s)}
        for group in subjects & members.keys():
            people.update(m.lower() for m in members[group] if is_person_subject(m))
        return frozenset(people)

    places = {
        ns: (subjects, named(subjects), named(subjects | added)) for ns, subjects in held.items()
    }
    total, granted = 0, frozenset[str]()
    if subjects_named & ORG_WIDE:
        # The people after the grant include those before it.
        candidates = set().union(*(after for _, _, after in places.values()))
        total, granted = await grants_repo.org_people_among(org, sorted(candidates))

    def admitted(subjects: set[str], people: frozenset[str], public: bool) -> Readers:
        wide = bool(subjects & ORG_WIDE)
        others = total - len(people & granted) if wide else 0
        return Readers(people, public, wide, others)

    widened = {}
    for ns, (subjects, people_before, people_after) in places.items():
        public = PUBLIC in subjects and public_serves
        before = admitted(subjects, people_before, public)
        after = admitted(subjects | added, people_after, public) if added else before
        new = after.people - before.people
        if before.org_wide:
            new -= granted  # they read through `everyone` already
        elif after.others:
            new |= {EVERYONE}
        widened[ns] = Widened(before, after, frozenset(new))
    return widened


async def grants_on(org: str, places: Sequence[str]) -> list[Grant]:
    """Each live grant on `places` as (namespace, subject, rank), as `widened_in` reads
    them, past every write a replica acknowledged."""
    return await grants_repo.lineage_grants(org, sorted(set(places)))


async def listed_to_caller(org: str, collections: Collection[str]) -> set[str]:
    """Of `collections`, those whose grants the request may list: where it holds viewer
    or above, the role `grants.list` needs there; every one with no request bound."""
    auth = current_auth()
    if auth is None or not collections:
        return set(collections)
    roles = await sharing.roles(auth, org, sorted(collections))
    return {ns for ns in collections if (roles.get(ns) or 0) >= Role.VIEWER}


async def opened_publicly(org: str, namespace: str) -> bool:
    """Whether a live `public` grant on `namespace` itself opens it past any count of its
    readers: one on a collection above it opens only that collection, and none opens
    anything while the org's public grants are off (`public_grants.serves`)."""
    granted = await grants_repo.lineage_grants(org, [namespace])
    return any(
        is_public(s) for s in sharing.reach_map(namespace, granted)
    ) and await public_grants.serves(org)


__all__ = [
    "Grant",
    "Readers",
    "Widened",
    "below",
    "grants_on",
    "lineage",
    "listed_to_caller",
    "opened_publicly",
    "readers",
    "readers_in",
    "widened_in",
]
