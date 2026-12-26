"""What a content shard's statements check access by: the caller's principals, each
namespace's withholding terms on the head's own columns, and, for a mirrored copy, main's
check over the copy's list (docs/architecture/content-shards.md#access-groups).

A request carries principals, never groups: a reader of a namespace of per-file shares may
read tens of millions of groups, and the statement joins `access_members` on its candidates'
groups instead. A person's principals (`groups_domain.principals`) are their verified
addresses, the owner keys of their handle and of each address, and the upstream groups whose
current membership row names one of the addresses, every one, uncapped. They are kept per
reader for the narrowing only, under the grant fence (`grant_cache.fresh`, an org's grant
and group marks), so a lagging copy only costs that reader recall until it is read again.
A bot reads as the principals its sources map it to, and a caller with no person as
`anyone`.

Main judges a mirrored copy's list: the process runs `ReadPlan.admits` over the copy's
list, its group's list with the time the head keeps, with the plan's group evidence read on
every check and no admission kept. An interned list never changes, so lists are kept by
group id. A copy past its source's recheck age is not served on that alone: the served
path asks its source first, as main's `ReadPlan.confirm` does (`mirror_admitted`).

What a request withholds is `copy_freshness.withheld`'s answer, turned into terms on the
head's address and tags (`HeadTerms`); the namespaces the request's audience cut leave its
set, and a strict caller is refused rather than served less where something was not read.
"""

from __future__ import annotations

import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any
from uuid import UUID

from server.auth.reader_identity import ReaderIdentity
from server.core import ch, grant_cache
from server.core.naming import is_mirror_name
from server.core.ttl_cache import ENTRY_LIFE_MAX_S, TtlCache
from server.knowledge.app import copy_freshness
from server.knowledge.app.copy_freshness import StampsUnread, Withheld
from server.knowledge.app.source_access import Mapped, ReadPlan, classifies, opts_in
from server.knowledge.domain import access_groups as groups_domain
from server.knowledge.domain.access_groups import (
    AccessScope,
    HeadTerms,
    MirroredCopy,
    SourceTraits,
    StoredList,
)
from server.knowledge.domain.assigned_source import is_copy_address
from server.knowledge.domain.org_identity import ORG_SOURCE_ID
from server.knowledge.store import access_groups as store
from server.knowledge.store import group_members
from server.knowledge.store import org_identity as org_store
from server.settings import settings

# Each person's principals, keyed (org, lowered subject), with the org's grant and group
# marks they were read at and the identity they were read for.
_principals: TtlCache[tuple[str, str], tuple[tuple[int, int], ReaderIdentity, frozenset[bytes]]] = (
    TtlCache(
        lambda: settings.grant_cache_ttl_seconds, name="knowledge.access_principals", maxsize=10_000
    )
)
# Each group's stored list, keyed (org_id, ns_id, group): it never changes once interned,
# and names people, so it is kept no longer than an erasure receipt's bound.
_lists: TtlCache[tuple[int, int, bytes], StoredList] = TtlCache(
    ENTRY_LIFE_MAX_S, name="knowledge.access_group_lists", maxsize=10_000
)


def reset() -> None:
    """Tests only."""
    _principals.clear()
    _lists.clear()


def source_traits(row: Mapping[str, Any]) -> SourceTraits:
    """What an `active_sources` row says about the lists the writer interns for it."""
    data = dict(row)
    return SourceTraits(discover_org_wide=opts_in(data), classified=classifies(data))


async def reader_principals(org: str, reader: ReaderIdentity | None) -> frozenset[bytes]:
    """The principals of `reader`, the person a credential may read lists as; `anyone`
    alone for none. Kept per reader while the grant fence is fresh and the org's grant and
    group marks have not moved, for `grant_cache_ttl_seconds` at most."""
    if reader is None:
        return groups_domain.principals()
    key = (org, reader.subject.lower())
    marks = (grant_cache.mark(org, grant_cache.GRANTS), grant_cache.mark(org, grant_cache.GROUPS))
    hit = _principals.get(key)
    if hit is not None and grant_cache.fresh() and hit[0] == marks and hit[1] == reader:
        return hit[2]
    started = time.monotonic()
    found = groups_domain.principals(
        subject=reader.subject,
        emails=reader.emails,
        domains=reader.domains,
        groups=await _upstream_groups(org, reader.emails),
    )
    _principals.put(key, (marks, reader, found), started=started)
    return found


async def _upstream_groups(org: str, emails: Collection[str]) -> list[tuple[str, str]]:
    """Every (source id, group) whose membership names one of `emails`, and for each org
    identity group among them its addresses too, which a source whose directory is
    authoritative names it by."""
    found = await group_members.groups_naming(org, emails)
    directory = sorted({group for source, group in found if source == ORG_SOURCE_ID})
    if directory:
        rows = await org_store.groups_of(org, directory)
        found += [(ORG_SOURCE_ID, str(a)) for r in rows for a in r["emails"]]
    return found


def bot_principals(mappings: Mapping[tuple[str, str], Mapped]) -> frozenset[bytes]:
    """The principals a bot reads as: `anyone`, and each email and group a source maps it
    to, a group under that source, which every list of the source keys its groups under
    whatever evidence proves them. Never an owner or a domain."""
    return groups_domain.principals(
        emails={e for m in mappings.values() for e in m.emails},
        groups={(key[1], g) for key, m in mappings.items() for g in m.groups},
    )


async def plan_principals(plan: ReadPlan) -> frozenset[bytes]:
    """The principals of a mirror leg's reader: the plan's person, else the bot its
    mappings read as, else `anyone` alone."""
    if plan.reader is None and plan.bot is not None:
        return bot_principals(plan.mappings)
    return await reader_principals(plan.org, plan.reader)


def head_terms(held: Withheld, namespace: str) -> HeadTerms:
    """`held`'s withholding in `namespace` as terms on the head's address and tags: the
    copies of each source past its bound or switched away (their retirement rows' ids,
    whatever the source's row says now), every copy address where the stamps were not
    read, each withheld native source's `source:<name>` tag, and any `source:` tag where
    the withhold cards were not read."""
    return HeadTerms(
        copy_sources=frozenset(source for ns, source in held.pairs if ns == namespace),
        copies=namespace in held.unread,
        tags=frozenset(tag for ns, tag in held.tagged if ns == namespace),
        any_source_tag=namespace in held.unread_native,
    )


def refuses(held: Withheld, namespace: str, uris: Sequence[str] | None = None) -> bool:
    """Whether a strict caller, to whom a missing address means a deleted document, is
    refused in `namespace` (main's `kept` with `strict`): a copy address where the stamps
    were not read, any other where the withhold cards or their sources' registrations or
    clocks rows were not. `uris` are the addresses a fetch names; a statement that has not
    read its rows yet (None) may meet either. The documents' tags are the heads' own,
    read by the statement that applies them."""
    copies = uris is None or any(is_copy_address(u) for u in uris)
    native = uris is None or any(not is_copy_address(u) for u in uris)
    return (copies and namespace in held.unread) or (
        native and (namespace in held.unread_native or namespace in held.unread_clocks)
    )


async def shard_scope(
    org: str,
    namespaces: Mapping[str, int],
    principals: frozenset[bytes],
    *,
    audience: Collection[str] = (),
    strict: bool = False,
    fetched: Mapping[str, Sequence[str]] | None = None,
) -> AccessScope:
    """The scope of one request over `namespaces` (name to ns_id), less those its
    `audience` cut, for a caller of `principals`: each namespace's head terms, and the
    ordinary ones, whose namespace-wide groups pass. With `strict`, raises StampsUnread
    where `refuses`, for the addresses `fetched` names in a namespace or for any."""
    asked = {ns: ns_id for ns, ns_id in namespaces.items() if ns not in audience}
    held = await copy_freshness.withheld(org, sorted(asked))
    if strict:
        unread = [ns for ns in asked if refuses(held, ns, (fetched or {}).get(ns))]
        if unread:
            raise StampsUnread(f"the withhold state of {sorted(unread)} was not read")
    return AccessScope(
        principals,
        {ns_id: head_terms(held, ns) for ns, ns_id in asked.items()},
        frozenset(ns_id for ns, ns_id in asked.items() if not is_mirror_name(ns)),
    )


async def group_lists(
    client: ch.ContentShardClient, org_id: int, ns_id: int, groups: Iterable[bytes]
) -> dict[bytes, StoredList]:
    """The stored list of each of `groups` the namespace holds, kept once read."""
    wanted = list(dict.fromkeys(groups))
    found = {g: hit for g in wanted if (hit := _lists.get((org_id, ns_id, g))) is not None}
    missing = [g for g in wanted if g not in found]
    if missing:
        read = await store.lists(client, org_id, ns_id, missing)
        for group, stored in read.items():
            _lists.put((org_id, ns_id, group), stored)
        found |= read
    return found


def shown_sources(plan: ReadPlan, mirror: str) -> frozenset[UUID]:
    """The sources of mirror namespace `mirror` that set `discover_org_wide` now, as the
    plan read their registrations: their fetch-only member rows count for search and
    listing (`access_groups.access_sql`'s `shown`)."""
    return frozenset(UUID(source) for ns, source in plan.opted_in if ns == mirror)


async def mirror_admitted(
    plan: ReadPlan,
    mirror: str,
    copies: Mapping[bytes, MirroredCopy],
    lists: Mapping[bytes, StoredList],
    *,
    shown: bool,
) -> frozenset[bytes]:
    """The keys of `copies`, mirrored heads of mirror namespace `mirror`, whose list admits
    the plan's reader now by main's check (`ReadPlan.admits`, its group evidence read for
    this call): each copy's group's list from `lists` with the time the head keeps, so a
    worker's copy is judged by its own list's age, and with `shown`, for search and
    listing, that main's `discoverable` shows. A group the shard does not hold, a
    namespace-wide one and an unread list admit nobody.

    The check is main's `check` less its `confirm`: a copy of a source with a recheck age
    whose listing is past it is still to be asked of its source, and withheld where it
    cannot be asked, before it is served (`ReadPlan.confirm`)."""
    # Copies read together share a group and a time, so each distinct one is built once.
    forms: dict[MirroredCopy, tuple[str, str, str]] = {}
    for copy in set(copies.values()):
        stored = lists.get(copy.group)
        if stored is not None and not stored.namespace_wide:
            form = groups_domain.copy_list(stored.access_json, copy.checked_at)
            forms[copy] = (mirror, str(stored.source_id), form)
    sets = {key: forms[copy] for key, copy in copies.items() if copy in forms}
    if not sets:
        return frozenset()
    admitted = await plan.admits(sorted(set(sets.values())), shown=shown)
    return frozenset(key for key, s in sets.items() if s in admitted)


__all__ = [
    "bot_principals",
    "group_lists",
    "head_terms",
    "mirror_admitted",
    "plan_principals",
    "reader_principals",
    "refuses",
    "reset",
    "shard_scope",
    "shown_sources",
    "source_traits",
]
