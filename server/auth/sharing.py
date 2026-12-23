"""Collections: namespaces read and written only through grants, inherited down
a tree (docs/architecture/sharing.md).

A request's principals are its subject, the groups that list it, the agent an
end-user token signs in, everyone in the org and the public principal. On a
collection, the best role any of them holds on the collection or on one of its
ancestors decides, but the public principal's: its grant opens only the collection
it names, at most to read; nothing else does. A token's
namespace claim or an org admin role reaches no collection, and a scoped or
delegated token reaches one no further than its own claim (and its creator's
role) there. A child only adds to what its parents grant: to narrow, it is
detached.

A personal collection belongs to the one end user its name is derived from;
it takes no grant and sits in no tree. A `col-` name that is in no tree (deleted,
never created) admits no one. A service account reaches a collection only by its
own grants: unlike an ordinary namespace, never through an inheriting creator.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any

from server.core import collection_tree, grant_cache, pg, pg_grants, pg_groups
from server.core.errors import BACKEND_NOT_NOW
from server.core.grant_sql import GRANT_RANK_SQL, LIVE_GRANT
from server.core.listed_names import quoted_name, quoted_scope
from server.core.principals import (
    COLLECTION_PREFIX,
    EVERYONE,
    PERSONAL_PREFIX,
    PUBLIC,
    USER,
    is_public,
    personal_name,
    principal_id,
)
from server.operations.base import Role, grant_rank, rank_role

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from server.auth.jwt import AuthorizationClaims

log = logging.getLogger(__name__)

# What a request names its end user's personal collection by.
PERSONAL_ALIAS = "@me"


def is_collection(namespace: str) -> bool:
    """A collection is known by its name, so the gate needs no read to tell one, and
    nothing that fails to load can let another rule admit one. The prefixes are
    reserved: `namespace.register` and `namespace.restore` refuse them."""
    return namespace.startswith(COLLECTION_PREFIX)


def is_personal(namespace: str) -> bool:
    return namespace.startswith(PERSONAL_PREFIX)


def collection_kind(namespace: str) -> str | None:
    """`personal` or `collection` for a name with a collection's reserved prefix, else None."""
    if is_personal(namespace):
        return "personal"
    return "collection" if is_collection(namespace) else None


@dataclass(frozen=True)
class Tree:
    """An org's collections, personal ones aside: each one's parent ('' for a root)."""

    parent: dict[str, str] = field(default_factory=dict)

    def lineage(self, namespace: str) -> list[str]:
        """`namespace` and its ancestors, nearest first, at most MAX_DEPTH of
        them. A cycle stops the walk where it repeats."""
        return collection_tree.lineage(self.parent, namespace)

    @cached_property
    def children(self) -> dict[str, list[str]]:
        kids: dict[str, list[str]] = {}
        for child, parent in self.parent.items():
            if parent:
                kids.setdefault(parent, []).append(child)
        return kids

    def height(self, namespace: str) -> int:
        """Levels of collections below `namespace` (0 for a leaf)."""
        level, depth, seen = [namespace], 0, {namespace}
        while level := [c for ns in level for c in self.children.get(ns, ()) if c not in seen]:
            seen.update(level)
            depth += 1
        return depth

    def below(self, namespace: str) -> list[str]:
        """The collections under `namespace`, level by level and each level in name order,
        MAX_DEPTH levels down."""
        out: list[str] = []
        seen, level = {namespace}, [namespace]
        for _ in range(collection_tree.MAX_DEPTH):
            level = sorted(c for ns in level for c in self.children.get(ns, ()) if c not in seen)
            if not level:
                break
            seen.update(level)
            out += level
        return out

    def with_descendants(self, roots: set[str]) -> set[str]:
        """`roots` and every collection below one of them, MAX_DEPTH levels down."""
        seen = set(roots)
        level = list(roots)
        for _ in range(collection_tree.MAX_DEPTH):
            level = [c for ns in level for c in self.children.get(ns, ()) if c not in seen]
            if not level:
                break
            seen.update(level)
        return seen


async def tree(org: str) -> Tree:
    """The org's collection tree, cached with its grants."""
    return await grant_cache.org_value(grant_cache.COLLECTIONS, org, load_tree)


async def load_tree(org: str) -> Tree:
    """The org's collection tree as stored now (`collection.move` reads it
    under its claim)."""
    return Tree(parent={str(r["namespace"]): str(r["parent"] or "") for r in await tree_rows(org)})


async def tree_rows(org: str) -> list[dict[str, Any]]:
    if pg.enabled():
        return await pg_groups.tree_rows(org)
    from server.core.ch import get_client, own_write_reads

    with own_write_reads():
        return await get_client().query_all(
            """
            SELECT namespace, parent
            FROM loom.collections FINAL
            WHERE org = {org:String} AND NOT deleted
            """,
            params={"org": org},
        )


async def groups_of(org: str, principal: str) -> list[str]:
    """The `group:<id>` principals whose members include `principal`. Under Postgres one
    read of the members' index for the principal, cached for it alone; else the org's
    memberships, read once for every principal."""
    if pg.enabled():
        return await grant_cache.member_value(org, principal, _member_groups)
    members = await grant_cache.org_value(grant_cache.GROUPS, org, _load_groups)
    return members.get(principal, [])


async def members_by_group(org: str, groups: Iterable[str]) -> dict[str, list[str]]:
    """Each of `groups` (`group:<id>` principals) with its members, sorted: the inverse of
    the memberships `groups_of` reads. A deleted group, or one with none, has []. Under
    Postgres one read of each group, else from the org's memberships read once. A failed
    read raises."""
    wanted = {g: g.removeprefix("group:") for g in groups if g.startswith("group:")}
    if not wanted:
        return {}
    if pg.enabled():
        out: dict[str, list[str]] = {}
        for principal, group_id in wanted.items():
            row = await pg_groups.group(org, group_id)
            out[principal] = sorted(str(m) for m in (row or {}).get("members") or ())
        return out
    members = await grant_cache.org_value(grant_cache.GROUPS, org, _load_groups)
    inverse: dict[str, list[str]] = {g: [] for g in wanted}
    for member, of in members.items():
        for g in of:
            if g in inverse:
                inverse[g].append(member)
    return {g: sorted(m) for g, m in inverse.items()}


async def groups_with_members(org: str) -> frozenset[str]:
    """The `group:<id>` principals of the org that are live and have a member: a deleted
    or empty group is not one. Under ClickHouse-only from the value `groups_of` reads."""
    if pg.enabled():
        return await grant_cache.org_value(grant_cache.GROUPS, org, _live_groups)
    members = await grant_cache.org_value(grant_cache.GROUPS, org, _load_groups)
    return frozenset(group for groups in members.values() for group in groups)


async def _member_groups(org: str, principal: str) -> list[str]:
    return [f"group:{g}" for g in await pg_groups.member_groups(org, principal)]


async def _live_groups(org: str) -> frozenset[str]:
    return frozenset(f"group:{g}" for g in await pg_groups.groups_with_members(org))


async def _load_groups(org: str) -> dict[str, list[str]]:
    from server.core.ch import get_client, own_write_reads

    with own_write_reads():
        rows = await get_client().query_all(
            """
            SELECT group_id, members
            FROM loom.principal_groups FINAL
            WHERE org = {org:String} AND NOT deleted
            """,
            params={"org": org},
        )
    out: dict[str, list[str]] = {}
    for r in rows:
        for member in r["members"] or []:
            out.setdefault(str(member), []).append(f"group:{r['group_id']}")
    return out


async def principals(auth: AuthorizationClaims, org: str) -> list[str]:
    """Every grant subject this request holds: its own, its groups', its
    agent's, `everyone` and `public` (the caller checked it may act in `org`)."""
    out = [auth.subject, *await groups_of(org, auth.subject), EVERYONE, PUBLIC]
    if auth.agent_principal:
        out.append(auth.agent_principal)
    return out


def owns_personal(auth: AuthorizationClaims, org: str, namespace: str) -> bool:
    """True when `namespace` is the personal collection of the end user `auth` runs as."""
    return bool(principal_id(auth.subject, USER)) and namespace == personal_name(org, auth.subject)


def _best(
    maps: list[grant_cache.GrantMap],
    lineage: list[str],
    own: Sequence[grant_cache.GrantMap] = (),
) -> Role | None:
    """The highest role `maps` grant on a collection or an ancestor, and `own` on the
    collection itself, at most viewer: a public grant opens only the collection it
    names."""
    inherited = max((m.rank(ns) or 0 for m in maps for ns in lineage), default=0)
    direct = max((m.rank(lineage[0]) or 0 for m in own), default=0) if lineage else 0
    return rank_role(max(inherited, min(direct, grant_rank("viewer"))))


async def _subject_maps(
    org: str, subjects: Sequence[str]
) -> tuple[list[grant_cache.GrantMap], list[grant_cache.GrantMap]]:
    """`_grant_maps(org, subjects)` with the public principal's map apart: (the others,
    [the public principal's]). A subject is told by its name, wherever it sits."""
    maps = await _grant_maps(org, list(subjects))
    shared = [m for s, m in zip(subjects, maps, strict=True) if not is_public(s)]
    own = [m for s, m in zip(subjects, maps, strict=True) if is_public(s)]
    return shared, own


def _shared(
    collections: Tree, maps: list[grant_cache.GrantMap], own: list[grant_cache.GrantMap]
) -> set[str]:
    """The shared collections `maps` grant, with every collection below them, and those
    `own` grant themselves, without their children."""
    granted = {
        ns for m in maps for ns, rank in m.ranks.items() if rank and ns in collections.parent
    }
    opened = {ns for m in own for ns, rank in m.ranks.items() if rank and ns in collections.parent}
    return collections.with_descendants(granted) | opened


def _claim_limits(
    auth: AuthorizationClaims, org: str, namespace: str
) -> list[tuple[Role | None, str]]:
    """Each limit the token's own claim sets on `namespace`, whatever its grants, with what
    the claim must say to lift it: `viewer` outside its `ns_write` set; for a scoped or
    delegated token, nothing (None) unless the claim names `namespace` (a `*` does not), and
    no more than the claim's own role there (None for a role no grant carries)."""
    limits: list[tuple[Role | None, str]] = []
    if auth.write_namespaces and not auth.can_write(org, namespace):
        limits.append((Role.VIEWER, "this token's write set (ns_write) must include it"))
    if not (auth.has_ns_roles() or auth.creator):
        return limits
    from server.auth.authz import names_namespace  # authz imports this module

    if not names_namespace(auth, org, namespace):
        limits.append((None, "this token's claim must name it"))
    elif auth.has_ns_roles():
        limits.append(
            (
                auth.effective_role(org, namespace),
                "this token's claim must name it with at least {role}",
            )
        )
    else:
        own = max(auth.wielded_roles, key=lambda r: r.value, default=None)
        limits.append((own, "this token's claim must carry at least {role}"))
    return limits


def _claim_ceiling(auth: AuthorizationClaims, org: str, namespace: str) -> Role | None:
    """The most the token's own claim lets it hold on `namespace` (`_claim_limits`): None
    for nothing, `admin` when the claim sets no limit."""
    ceilings = [limit for limit, _ in _claim_limits(auth, org, namespace)]
    if None in ceilings:
        return None
    return min([Role.ADMIN, *ceilings], key=lambda r: r.value)  # type: ignore[union-attr]


def _capped(
    auth: AuthorizationClaims, org: str, namespace: str, granted: Role | None, creator: Role | None
) -> Role | None:
    """`granted`, no further than the token's own claim allows (`_claim_ceiling`), and for
    a delegated token no further than its creator's role there (`creator`)."""
    if granted is None:
        return None
    ceilings = [granted, _claim_ceiling(auth, org, namespace), *([creator] if auth.creator else [])]
    if None in ceilings:
        return None
    return min(ceilings, key=lambda r: r.value)  # type: ignore[union-attr]


async def granted_role(org: str, subject: str, namespace: str) -> Role | None:
    """The role `subject`'s grants give it on the shared collection `namespace`, read as
    `roles` reads them (its own, its groups' and everyone's, there or on a collection
    above), with no token to cap it. A failed read raises."""
    collections = await tree(org)
    if namespace not in collections.parent:
        return None
    maps, own = await _subject_maps(
        org, [subject, *await groups_of(org, subject), EVERYONE, PUBLIC]
    )
    return _best(maps, collections.lineage(namespace), own)


async def role(auth: AuthorizationClaims, org: str, namespace: str) -> Role | None:
    """The request's role on the collection `namespace`."""
    return (await roles(auth, org, [namespace]))[namespace]


async def roles(
    auth: AuthorizationClaims, org: str, namespaces: list[str]
) -> dict[str, Role | None]:
    """The request's role on each collection of `namespaces`, reading the tree,
    the principals and their grant maps once. A personal collection needs no
    read: its name says whose it is. A platform admin holds admin on every one
    (`check` admits it)."""
    if auth.has_role(Role.PLATFORM_ADMIN):
        return dict.fromkeys(namespaces, Role.ADMIN)
    out = {
        ns: (Role.ADMIN if owns_personal(auth, org, ns) else None)
        for ns in namespaces
        if is_personal(ns)
    }
    shared = [ns for ns in namespaces if ns not in out]
    if not shared:
        return out
    collections = await tree(org)
    maps, own = await _subject_maps(org, await principals(auth, org))
    # Every creator holds the public principal as every caller does.
    creator, creator_own = (
        await _subject_maps(org, [auth.creator, PUBLIC]) if auth.creator else ([], [])
    )
    for ns in shared:
        if ns not in collections.parent:
            out[ns] = None  # a `col-` name not in the tree admits only a platform admin
            continue
        lineage = collections.lineage(ns)
        out[ns] = _capped(
            auth, org, ns, _best(maps, lineage, own), _best(creator, lineage, creator_own)
        )
    return out


# Grant-map reads one request runs at once: each holds a ClickHouse connection.
# not a setting: one request's fan-out; the ClickHouse pool bounds the total
_GRANT_READS_AT_ONCE = 8


async def _grant_maps(org: str, subjects: list[str]) -> list[grant_cache.GrantMap]:
    """Each subject's grant map, read a few side by side: a user in many groups
    waits a few round trips after a grant change, not one per group, and leaves
    the pool to other requests."""
    maps: list[grant_cache.GrantMap] = []
    for i in range(0, len(subjects), _GRANT_READS_AT_ONCE):
        batch = subjects[i : i + _GRANT_READS_AT_ONCE]
        maps.extend(await asyncio.gather(*(grant_cache.grant_map(org, s) for s in batch)))
    return maps


async def reach_map(org: str, lineage: Sequence[str]) -> dict[str, int]:
    """Each subject's best live grant over `lineage` (a collection, then its ancestors, as
    `Tree.lineage` gives them), as its rank: what the collection's readers hold through
    grants, as `_best` reads them. The public principal's grant counts on `lineage[0]`
    alone, at most viewer, so a collection placed under one granted to the public gains
    nothing from it. A subject with no rank is left out; a failed read raises."""
    if not lineage:
        return {}
    if pg.enabled():
        rows = await pg.fetch_rows(
            f"SELECT namespace, subject, {pg_grants.RANK} AS rank FROM loom.namespace_grants"
            f" WHERE org = $1 AND namespace = ANY($2::text[]) AND {LIVE_GRANT}",
            org,
            list(lineage),
        )
    else:
        from server.core.ch import get_client, sequential_reads

        with sequential_reads():
            rows = await get_client().query_all(
                f"SELECT namespace, subject, {GRANT_RANK_SQL} AS rank"
                " FROM loom.namespace_grants FINAL"
                " WHERE org = {org:String} AND namespace IN {lineage:Array(String)}"
                f" AND {LIVE_GRANT}",
                params={"org": org, "lineage": list(lineage)},
            )
    viewer = grant_rank("viewer")
    ranks: dict[str, int] = {}
    for r in rows:
        subject, rank = str(r["subject"]), int(r["rank"])
        if is_public(subject):
            rank = min(rank, viewer) if r["namespace"] == lineage[0] else 0
        if rank > ranks.get(subject, 0):
            ranks[subject] = rank
    return ranks


async def audience_collections(org: str, principals: Sequence[str]) -> set[str]:
    """The shared collections `principals` read together, as `readable` reads them for a
    caller holding exactly them, with no token to cap them; never a personal one. A
    failed read raises."""
    collections = await tree(org)
    maps, own = await _subject_maps(org, principals)
    return _shared(collections, maps, own)


async def readable(auth: AuthorizationClaims | None, org: str) -> list[str]:
    """Every collection of `org` the request may read, sorted; none (but the
    user's own) when the tree or a grant cannot be read. Under a request's narrowed
    audience (`reach`) only those the audience reads too, and never a personal one: the
    rest are noted as withheld."""
    from server.auth import reach
    from server.auth.authz import may_act_in_org
    from server.auth.fail_closed import note_unreadable

    if auth is None or not may_act_in_org(auth, org):
        return []
    found: set[str] = set()
    if principal_id(auth.subject, USER):
        found.add(personal_name(org, auth.subject))
    try:
        collections = await tree(org)
        if auth.has_role(Role.PLATFORM_ADMIN):
            shared = set(collections.parent)
        else:
            maps, own = await _subject_maps(org, await principals(auth, org))
            shared = _shared(collections, maps, own)
            if auth.has_ns_roles() or auth.creator:
                capped = await roles(auth, org, sorted(shared))
                shared = {ns for ns, r in capped.items() if r is not None}
    except BACKEND_NOT_NOW:
        raise  # an outage answers 503, as for any namespace: never "every share is gone"
    except Exception as e:  # noqa: BLE001 — what cannot be read is not readable
        log.warning("readable collections of %s in %s not resolved: %s", auth.subject, org, e)
        note_unreadable()
        return [] if reach.narrowed() else sorted(found)
    return sorted(await _for_audience(org, found | shared))


async def _for_audience(org: str, names: set[str]) -> set[str]:
    """`names` cut to what the bound request's narrowed audience reads, each one cut noted
    as withheld; `names` as they are under no audience."""
    from server.auth import reach

    bound = reach.current()
    if bound is None or not bound.narrowed:
        return names
    shared = {n for n in names if not is_personal(n)}
    kept = await reach.audience_allows(org, shared, bound.audience)
    for ns in sorted(names - kept):
        reach.note_withheld(ns)
    return set(kept)


def claim_cap(
    auth: AuthorizationClaims, org: str, namespace: str, required_role: Role
) -> str | None:
    """What the token's own claim must say when it, rather than a missing grant, keeps the
    token below `required_role` on `namespace` (`_claim_limits`, the limits the gate
    applies): every limit that does, so one re-mint lifts them all; None when none does.
    Read from the token alone, so it says nothing about the collection."""
    role = required_role.name.lower()
    needs = [
        why.format(role=role)
        for limit, why in _claim_limits(auth, org, namespace)
        if limit is None or limit.value < required_role.value
    ]
    return ", and ".join(needs) or None


async def check(auth: AuthorizationClaims, required_role: Role, org: str, namespace: str) -> None:
    """The gate for a collection: PermissionError unless the request holds
    `required_role` there. A platform admin (an operator's erasure or export)
    passes."""
    from server.auth import authz
    from server.auth.fail_closed import note_unreadable

    if auth.has_role(Role.PLATFORM_ADMIN):
        return
    # Another org's caller gets the short refusal: the advice could not work for it.
    if not authz.may_act_in_org(auth, org):
        raise missing(auth, required_role, org, namespace)
    try:
        have = await role(auth, org, namespace)
    except BACKEND_NOT_NOW:
        raise  # an outage answers 503, as for any namespace, so a caller retries
    except Exception as e:  # a tree or grant that cannot be read admits nothing: refused
        note_unreadable()
        # Unverified, not refused for a missing grant: the short words, so a caller that holds
        # one retries rather than asking for it.
        noted = authz.wielding_admits(auth)
        raise PermissionError(
            authz.unwielded_note(_words(auth, org, namespace), noted, auth)
        ) from e
    if have is not None and have.value >= required_role.value:
        return
    raise missing(auth, required_role, org, namespace)


def _words(auth: AuthorizationClaims, org: str, namespace: str) -> str:
    # The same words whether or not the collection exists, so they confirm nothing.
    # "collection" comes from the reserved prefix this gate runs on, not from a lookup.
    # Built where a refusal is raised: an admitted call measures no name.
    where = quoted_scope(org, namespace)
    return f"principal {quoted_name(auth.subject)} cannot access the collection {where}"


def missing(
    auth: AuthorizationClaims, required_role: Role, org: str, namespace: str
) -> PermissionError:
    """The refusal of a collection the request holds no `required_role` on, in the same
    words whether or not it exists, so it confirms nothing. Another org's caller, and
    someone else's personal collection (which takes no grant), get the short words: the
    advice could not work for them."""
    from server.auth import authz

    noted = authz.wielding_admits(auth)  # it passes any collection wielded
    if not authz.may_act_in_org(auth, org) or is_personal(namespace):
        return PermissionError(authz.unwielded_note(_words(auth, org, namespace), noted, auth))
    role_name = required_role.name.lower()
    # Read from the token alone, never from the grants: what the caller's grants reach on a
    # collection it cannot see would confirm the collection exists. A token its claim caps is
    # told both what it needs: a claim that names it, and a grant for the principal the
    # grants are read for (the token's own subject; a new token is capped to it).
    grant = f"a grant of at least {role_name} on it or a collection above it"
    needs = claim_cap(auth, org, namespace, required_role)
    holder = quoted_name(auth.subject)
    notes = (
        [needs, f"{holder} must hold {grant} (directly, through a group or to everyone)"]
        if needs
        else [f"a collection needs {grant}"]
    )
    if auth.creator:
        notes.append(f"its creator must hold at least {role_name} there too")
    return PermissionError(
        authz.unwielded_note(
            # The gate knows no transport: the MCP screen says how its connection reaches
            # the op.
            f"{_words(auth, org, namespace)}: {', and '.join(notes)}; collection.list (or the "
            "dashboard's Documents page) lists the ones you can read",
            noted,
            auth,
        )
    )
