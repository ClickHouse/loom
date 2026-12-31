"""The reads that say which documents of an erasure's scope a legal hold keeps: the held
namespaces, the held documents with their keys, chunk versions and originals, the
erasable pages of a held namespace past one filter, and a release runner's keys. A
user's scope reads originals from every stored version of a document, a namespace's from
the heads. A document held only through a head committed in Postgres and not yet
published is read from Postgres, and what ClickHouse stores at its address is read by
that address. The deliveries not yet settled at the address of a held head not yet
published are read by that address too, for either scope. A user's release runner
also reads the user's writes of its namespace that are no stored version yet
(`_users_unstored`).

SELECTs only, so they carry the hold subqueries a mutation cannot (`HELD_DOCUMENTS_SQL`).
Every read is sequentially consistent and a decision read (`ch.decision_reads`: a short
answer would leave a held document out), and any failure is `HoldsUnreadable`: an erasure
that cannot read the holds keeps every document (the saga fails and runs again). A user
scope takes the user's spellings, lower-cased (`saga_steps.folded_spellings`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from server.core import pg
from server.core.ch import decision_reads, sequential_reads
from server.core.ch_params import chunks, one_of
from server.core.naming import is_mirror_name, shadow_of, shadow_targets, target_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.vectors.index.classes import graph_tables
from server.erasure.domain.held_scope import (
    ERASABLE_PAGE,
    HELD_PARAMS,
    DocFilter,
    FilterOverflow,
    HeldScope,
    Kind,
    include,
)
from server.erasure.store.mutations import DOC_FILTER_KINDS
from server.erasure.store.predicates import DOCUMENT_PERSON, DRAFT_PERSON, ORG_UID, person_ends
from server.erasure.store.steps_index_vectors import CHUNK_COPIES
from server.erasure.store.steps_item_links import ALIAS_USER, FACET_USER, LINK_USER, SPELLED
from server.knowledge.domain.ingest_states import OPEN_STATES
from server.knowledge.domain.legal_holds import (
    HELD_DOCUMENTS_SQL,
    HeldSet,
    HoldsUnreadable,
    held_params,
    held_set_in,
    hold_from_row,
    originals_sql,
    source_name_of,
    source_names_of,
)
from server.knowledge.domain.owed_originals import INGESTION_SHAS

# Every table of kind `doc` whose rows a document step deletes by row (DOC_FILTER_KINDS
# less the document graph tables and their staging table, whose rows go by partition
# drop), plus loom.chunk_terms through its chunk rows (term = '', which carry source_uri),
# plus every `owner_doc` table through its owner (`owner_uri`). A table holding an
# owner-keyed table's rows in another order (loom.item_link_ends, loom.address_aliases,
# loom.document_facets) is read through that table, which every delete reaches after it,
# so a stopped run leaves its rows there: its sort key puts an address key or a field
# before the owner, which no page read prunes.
# loom.link_target_checks is the exception, read although its sort key puts the source
# name before the owner: the link steps delete check rows after their links, so a run
# stopped between the two leaves check rows no other table names. Each page of a held
# namespace therefore reads that namespace's check rows whole, about as many as its link
# rows (the cost: docs/architecture/legal-holds.md#erasures-and-legal-holds).
ADDRESS_TABLES: tuple[str, ...] = (
    "loom.documents",
    "loom.document_label_heads",
    "loom.chunks",
    "loom.chunk_terms",
    "loom.chunk_ivf",
    "loom.document_parses",
    "loom.document_anchors",
    "loom.document_open_marks",
    "loom.document_marks",
    "loom.document_mark_events",
    "loom.document_links",
    "loom.document_link_targets",
    "loom.datasets",
    "loom.dataset_rows",
    "loom.knowledge_held_items",
    "loom.discussion_turns",
    "loom.document_drafts",
    "loom.document_facet_items",
    "loom.item_derivations",
    "loom.item_links",
    "loom.link_target_checks",
    "loom.address_alias_owners",
)
_HELD_NS = "{held_ns:Array(String)}"
_UNPUBLISHED = "held_unpublished"  # the parameter of `bind_held`'s list of originals
_UIDS = "lowerUTF8(user_id) IN {uids:Array(String)}"
_LINK_USER = f"({_UIDS} OR lowerUTF8(target_user_id) IN {{uids:Array(String)}})"
# The user's rows of a table beyond its writer column, as the user's steps reach them: a
# link row naming them as its target's writer, a draft they acted on, decided or
# authorized (`DRAFT_PERSON`), a document version naming them as its publisher,
# protector or hidden-passage reviewer (`DOCUMENT_PERSON`), whose names the documents
# step blanks, and an item's links, link target checks, aliases and facet values naming
# their person entity or asserted by them (`steps_item_links`).
_USER_ROWS = {
    "loom.document_links": _LINK_USER,
    "loom.document_link_targets": _LINK_USER,
    "loom.document_drafts": DRAFT_PERSON,
    "loom.documents": f"({_UIDS} OR {DOCUMENT_PERSON})",
    "loom.item_links": LINK_USER,
    "loom.link_target_checks": LINK_USER,
    "loom.address_alias_owners": ALIAS_USER,
    "loom.document_facet_items": FACET_USER,
    "loom.item_derivations": SPELLED,
}


def _branch(table: str, *, user: bool, after: bool, among: bool = False) -> str:
    # A link or alias row belongs to the item that asserts it, its `owner_uri`.
    owned = DOC_FILTER_KINDS.get(table) == "owner_doc"
    uri = "owner_uri" if owned else "source_uri"
    where = f"org = {{org:String}} AND namespace IN {_HELD_NS}"
    if table == "loom.chunk_terms":
        where += " AND term = ''"
    if user:
        where += f" AND {_USER_ROWS.get(table, _UIDS)}"
    if after:
        where += f" AND (namespace, {uri}) > ({{a_ns:String}}, {{a_uri:String}})"
    if among:
        where += f" AND (namespace, {uri}) IN {{pairs:Array(Tuple(String, String))}}"
    named = "owner_uri AS source_uri" if owned else "source_uri"
    return f"SELECT namespace, {named} FROM {table} WHERE {where}"


def scope_addresses_sql(*, user: bool, after: bool = False, among: bool = False) -> str:
    """(namespace, source_uri) of every row of the held namespaces in ADDRESS_TABLES (the
    user's, for a user scope, `_USER_ROWS`; past the keyset `(a_ns, a_uri)` with
    `after`). Not loom.documents alone: another writer's later version of an address in
    the same month merges the user's row away there, while the user's chunks, chunk rows,
    parses, marks and turn maps of that address stay for the user's steps to delete.
    With `among`, only at the addresses bound as `{pairs}`, a condition of each table's
    own read."""
    branches = " UNION DISTINCT ".join(
        _branch(t, user=user, after=after, among=among) for t in ADDRESS_TABLES
    )
    return f"SELECT namespace, source_uri FROM ({branches})"


def _user(scope_type: str) -> bool:
    return scope_type not in ("namespace", "namespace_list", "session")


def _scope_namespaces(scope: str | Sequence[str]) -> list[str]:
    return [scope] if isinstance(scope, str) else sorted({str(x) for x in scope})


def _params(
    org: str,
    scope_type: str,
    held_ns: Sequence[str],
    spellings: Sequence[str],
    owners: Mapping[str, str],
) -> dict[str, Any]:
    params = held_params(org, held_ns, owners=owners)
    if _user(scope_type):
        if not spellings:
            # Without them a user's held documents would be read under one spelling only.
            raise TypeError("a user scope's held documents need the user's spellings")
        params["uids"] = params["spellings"] = sorted({s.lower() for s in spellings})
        params |= person_ends(org, params["spellings"])
    return params


async def _read(
    sql: str, params: dict[str, Any], *, ch: _CHClient | None = None, sliced: str = ""
) -> list[dict[str, Any]]:
    client = ch or _default_client()
    try:
        with sequential_reads(), decision_reads():
            if sliced:
                return await query_all_sliced(client, sql, params, sliced)
            return await client.query_all(sql, params=params)
    except Exception as e:  # an unread hold state means every document is held
        raise HoldsUnreadable(type(e).__name__) from e


# The mirror registry (server/knowledge/store/mirrors.py): under the Postgres authority
# its Postgres table, else loom.knowledge_mirrors. A mirror holds no holds of its own; the
# holds of the namespace it belongs to keep its copies, deleted mirrors' too. A derived
# shadow holds none either, and its target is named by its name, with no read.
_PG_MIRRORS = (
    "SELECT mirror, namespace FROM loom.knowledge_mirrors "
    "WHERE org = $1 AND namespace = ANY($2::text[])"
)
_CH_MIRRORS = (
    "SELECT mirror, namespace FROM loom.knowledge_mirrors FINAL "
    f"WHERE org = {{org:String}} AND namespace IN {_HELD_NS}"
)


async def _holders(
    org: str, names: Sequence[str] | None, *, ch: _CHClient | None = None
) -> tuple[set[str], dict[str, str]]:
    """The namespaces of `names` (any of the org's for None) with an active hold, and the
    mirrors and derived shadows of `names` (every one for None) whose namespace has one,
    with that namespace. `names` that hold no mirror's name are one statement filtered by
    them and their shadows' targets; otherwise the org's held namespaces and the mirror
    registry are read. HoldsUnreadable when a read fails."""
    scoped = names is not None and not any(map(is_mirror_name, names))
    where = f" AND namespace IN {_HELD_NS}" if scoped else ""
    asked = sorted({*(names or ()), *map(target_of, names or ())})
    rows = await _read(
        "SELECT DISTINCT namespace FROM loom.legal_holds FINAL "
        f"WHERE org = {{org:String}}{where} AND state = 'active'",
        {"org": org, "held_ns": asked},
        ch=ch,
    )
    held = sorted({str(r["namespace"]) for r in rows})
    if names is None:
        shadows = {shadow_of(ns): ns for ns in held}
    else:
        shadows = {s: t for s, t in shadow_targets(names).items() if t in held}
    if scoped or not held:
        return set(held).intersection(names or ()), shadows
    if not pg.enabled():
        found = await _read(_CH_MIRRORS, {"org": org, "held_ns": held}, ch=ch)
    elif pg.unstorable(org):
        found = []
    else:
        try:
            found = await pg.fetch(_PG_MIRRORS, org, [n for n in held if not pg.unstorable(n)])
        except Exception as e:  # an unread registry means every mirror copy is held
            raise HoldsUnreadable(type(e).__name__) from e
    owners = {str(r["mirror"]): str(r["namespace"]) for r in found}
    if names is None:
        return set(held), owners | shadows
    wanted = set(names)
    return wanted.intersection(held), {m: ns for m, ns in owners.items() if m in wanted} | shadows


async def _owners_of(
    org: str, held_ns: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """The namespace of each mirror of `held_ns` whose namespace has an active hold, and
    the target of each derived shadow; no read when none has a mirror's name."""
    shadows = shadow_targets(held_ns)
    if not any(map(is_mirror_name, held_ns)):
        return shadows
    return (await _holders(org, held_ns, ch=ch))[1] | shadows


async def scope_holders(
    org: str, scope_type: str, scope: str | Sequence[str], *, ch: _CHClient | None = None
) -> tuple[list[str], dict[str, str]]:
    """The scope's held namespaces (`held_namespaces`), and the namespace each held mirror
    or derived shadow among them belongs to: one read of the holds, and of the mirror
    registry when a mirror may be among them."""
    if scope_type == "session":
        return [], {}
    names = None if _user(scope_type) else _scope_namespaces(scope)
    if names is not None and not names:
        return [], {}
    held, owners = await _holders(org, names, ch=ch)
    return sorted(held | set(owners)), owners


async def held_params_of(
    org: str, held_ns: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Any]:
    """`held_params` of `held_ns`, each mirror among them whose namespace has an active
    hold paired with that namespace, and each derived shadow with its target: the holds a
    statement reads are active ones, so a mirror of a namespace with none has no pair to
    bind."""
    return held_params(org, held_ns, owners=await _owners_of(org, held_ns, ch=ch))


async def held_namespaces(
    org: str, scope_type: str, scope: str | Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """The namespaces of the scope with an active hold (any of the org's for a user), and
    the mirrors and derived shadows of the scope (every one of a held namespace for a
    user) whose namespace has one."""
    return (await scope_holders(org, scope_type, scope, ch=ch))[0]


async def bind_held(
    params: dict[str, Any],
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    uploads: bool = False,
    ch: _CHClient | None = None,
) -> str:
    """Binds the hold parameters of the scope's held namespaces, when it has any, for
    `held_exclusion`: the count of a scope no hold reaches keeps its statement. With
    `uploads`, for the counts of a user's scope that reach the user's upload records:
    also binds the originals the held heads not yet published name, any writer's, read
    here, before the counts, as `held_scope` reads them before the stored versions, and
    returns the term that reads them, `held_exclusion`'s `unpublished`. The list also
    holds the originals the versions ClickHouse stores at those heads' addresses name,
    and those the deliveries not yet settled there name (`_stored_at`), read after the
    heads. The list is bound whole, in as many parameters as it needs (`one_of`). ''
    with no held namespace, for a namespace's scope and without `uploads`."""
    held, owners = await scope_holders(org, scope_type, scope, ch=ch)
    if not held:
        return ""
    params |= held_params(org, held, owners=owners)
    if not (uploads and _user(scope_type)):
        return ""
    unpublished = await _unpublished(org, held, (), owners=owners, ch=ch)
    named = _named_originals(await _stored_at(org, unpublished, user=True, ch=ch), unpublished)
    term, bound = one_of(
        "(namespace, toString(sha256))", sorted(named), _UNPUBLISHED, of="Tuple(String, String)"
    )
    params |= bound
    return term


async def held_sets(
    org: str,
    namespaces: Sequence[str],
    *,
    owners: Mapping[str, str] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, HeldSet]:
    """What the active holds of each of `namespaces` cover, a mirror's by the source
    targets of its namespace's holds, a derived shadow's by every target of its target's.
    `owners`: the namespace of each held mirror and shadow among them, when the caller
    read it."""
    try:
        if owners is None:
            owners = await _owners_of(org, namespaces, ch=ch)
        of = {ns: owners.get(ns, ns) for ns in namespaces}
        rows = await _read(
            "SELECT org, namespace, hold_no, state, reason, targets, placed_by, placed_at, "
            "updated_by, updated_at, released_by, released_at, erased_at, version "
            f"FROM loom.legal_holds FINAL WHERE org = {{org:String}} AND namespace IN {_HELD_NS} "
            "AND state = 'active'",
            {"org": org, "held_ns": sorted(set(of.values()))},
            ch=ch,
        )
        return {
            ns: held_set_in(ns, (hold_from_row(r) for r in rows if str(r["namespace"]) == owner))
            for ns, owner in of.items()
        }
    except HoldsUnreadable:
        raise
    except Exception as e:  # a hold row this build cannot parse holds everything
        raise HoldsUnreadable(type(e).__name__) from e


async def scope_has_held_documents(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    user_id: str = "",
    spellings: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> bool:
    """Whether the erasure of the scope would skip a held document: a namespace scope
    with an active hold, a user with a row of a held document. HoldsUnreadable when a
    hold of the scope cannot be read, which would hold every document of its namespace."""
    held_ns, owners = await scope_holders(org, scope_type, scope, ch=ch)
    if not held_ns:
        return False
    await held_sets(org, held_ns, owners=owners, ch=ch)
    if not _user(scope_type):
        return True
    rows = await _read(
        f"SELECT 1 FROM ({scope_addresses_sql(user=True)}) "
        f"WHERE (namespace, source_uri) IN ({HELD_DOCUMENTS_SQL}) LIMIT 1",
        _params(org, scope_type, held_ns, spellings, owners),
        ch=ch,
    )
    if rows:
        return True
    return bool((await _unpublished(org, held_ns, spellings, owners=owners, ch=ch)).mine)


def _in_user_scope(user: bool) -> str:
    return f" AND (namespace, source_uri) IN ({scope_addresses_sql(user=True)})" if user else ""


def _own_originals_sql() -> str:
    """The (namespace, sha) of a user's own originals of the held namespaces that no
    stored version of a held document names (binds `{uid}`): those the user's upload
    records name, read by the key prefix `(org, user_id)`, and those the stored versions
    of the user's documents name. An original a replaced version named, or that no
    document names, is in no head, and is the user's to erase all the same. The user is
    matched as the step that deletes the records matches them (`ORG_UID`)."""
    return (
        "SELECT DISTINCT namespace, sha FROM ("
        "SELECT namespace, toString(sha256) AS sha FROM loom.blob_uploads "
        f"WHERE {ORG_UID} AND namespace IN {_HELD_NS} UNION ALL "
        "SELECT namespace, arrayJoin([blob_path, artifact_sha256]) AS sha FROM loom.documents "
        f"WHERE {ORG_UID} AND namespace IN {_HELD_NS}"
        f") WHERE sha != '' AND (namespace, sha) NOT IN ({originals_sql(held=True, stored=True)})"
    )


async def _own_postgres_originals(
    org: str, user_id: str, held_ns: Sequence[str]
) -> list[tuple[str, str]]:
    """Under the Postgres authority, the originals the user's upload records of the held
    namespaces name: the records are Postgres rows there. HoldsUnreadable when the read
    fails, so no step runs on a list that lacks them."""
    if not pg.enabled():
        return []
    from server.erasure.store import steps_pg

    try:
        return await steps_pg.uploaded_by(org, user_id, namespaces=list(held_ns))
    except Exception as e:  # an unread record may name an original the step must erase
        raise HoldsUnreadable(type(e).__name__) from e


# A head: (namespace, source_uri, source name, blob_path, artifact_sha256).
_Head = tuple[str, str, str, str, str]


class Unpublished(NamedTuple):
    """The held heads committed in Postgres and not yet published (`_unpublished`)."""

    # The scope's: every head, or for a user those they wrote or that name them; under a
    # replay's bound, of those only the heads its erasure covered. For a user also
    # another writer's head that does not name them, whatever its times, where a row of
    # the user's is stored at its address: a row in ClickHouse, or in Postgres a
    # delivery not yet settled that the user wrote or that names the user. In
    # `held_scope`, also the heads its caller read as covered (`covered_heads`),
    # whatever holds are active and whatever deliveries they owe.
    mine: list[_Head]
    # The rest: for a user the other writers' that do not name the user, at an address
    # with no row of the user's, and under a replay's bound the heads its erasure did
    # not cover. None of the scope's documents, but for a user, in a run with no replay
    # bound, one that names an original of the user's upload records or at whose address
    # a version stored or not yet settled does (`_naming_recorded`): the originals they
    # name are kept all the same, and so are those the head ClickHouse stores at their
    # addresses names and those a delivery not yet settled there names, and for a user
    # those every version stored there names.
    others: list[_Head]


def _head_of(row: Mapping[str, Any]) -> _Head:
    """The head a row of `steps_pg.held_unpublished_heads` or `steps_pg.covered_heads`
    answers."""
    return (
        str(row["namespace"]),
        str(row["source_uri"]),
        source_name_of(list(row["tags"] or [])) or "",
        str(row["blob_path"] or ""),
        str(row["artifact_sha256"] or ""),
    )


async def _users_rows_at(
    org: str,
    held_ns: Sequence[str],
    spellings: Sequence[str],
    pairs: Collection[tuple[str, str]],
    *,
    owners: Mapping[str, str],
    ch: _CHClient | None = None,
) -> set[tuple[str, str]]:
    """Of the addresses `pairs` of the held namespaces, those where ClickHouse stores a
    row of the user's in a table of ADDRESS_TABLES (`_USER_ROWS`): one statement per
    64 KiB of addresses. HoldsUnreadable when a read fails."""
    rows = await _read(
        scope_addresses_sql(user=True, among=True),
        {**_params(org, "user_id", held_ns, spellings, owners), "pairs": sorted(pairs)},
        ch=ch,
        sliced="pairs",
    )
    return {(str(r["namespace"]), str(r["source_uri"])) for r in rows}


async def _unpublished(
    org: str,
    held_ns: Sequence[str],
    spellings: Sequence[str],
    *,
    owners: Mapping[str, str],
    before: datetime | None = None,
    sets: Mapping[str, HeldSet] | None = None,
    ch: _CHClient | None = None,
) -> Unpublished:
    """Under the Postgres authority, the heads committed in Postgres whose loom.documents
    row is not published yet and that a hold covers. HELD_DOCUMENTS_SQL reads
    loom.documents, so a new document of a held source is invisible to it until its
    delivery lands. One read answers every writer's, and says which are the scope's
    (`held_unpublished_heads`): those of `spellings`, and with `before`, a replay's
    bound, only the ones its erasure covered. The two lists are its rows split by that.
    For a user, another writer's head that does not name them (the read's `theirs`) is
    the scope's too where a row of the user's is stored at its address: in Postgres a
    delivery not yet settled that the user wrote or that names the user (the read's
    `users_delivery`), or a row in ClickHouse (`_users_rows_at`, asked only about such
    heads with no such delivery). The user's steps skip the rows there, and the release
    of the document's wait row erases them.
    `sets`: the `held_sets` of `held_ns`, when the caller read them."""
    if not pg.enabled() or not held_ns:
        return Unpublished([], [])
    from server.erasure.store import steps_pg

    if sets is None:
        sets = await held_sets(org, held_ns, owners=owners, ch=ch)
    tags = sorted({t for s in sets.values() for t in s.source_tags()})
    uris = sorted({u for s in sets.values() for u in s.docs})
    prefixes = sorted({p for s in sets.values() for p in s.repo_prefixes()})
    if not (tags or uris or prefixes):
        return Unpublished([], [])
    try:
        rows = await steps_pg.held_unpublished_heads(
            org,
            list(held_ns),
            tags,
            uris,
            prefixes,
            spellings=[s.lower() for s in spellings],
            before=before,
        )
    except Exception as e:  # an unread head may be held
        raise HoldsUnreadable(type(e).__name__) from e
    out = Unpublished([], [])
    theirs: set[tuple[str, str]] = set()  # asked of ClickHouse
    with_delivery: set[tuple[str, str]] = set()
    for r in rows:
        ns, uri, head_tags = str(r["namespace"]), str(r["source_uri"]), list(r["tags"] or [])
        held = sets.get(ns)
        if held is not None and held.covers(source_names_of(head_tags), uri):
            (out.mine if r["mine"] else out.others).append(_head_of(r))
            if r["theirs"]:
                (with_delivery if r["users_delivery"] else theirs).add((ns, uri))
    if not (spellings and (theirs or with_delivery)):
        return out
    stored = await _users_rows_at(org, held_ns, spellings, theirs, owners=owners, ch=ch)
    at = with_delivery | stored
    return Unpublished(
        [*out.mine, *(h for h in out.others if h[:2] in at)],
        [h for h in out.others if h[:2] not in at],
    )


def held_rows_sql(kind: Kind, *, user: bool = False, unpublished: str = "") -> str:
    """The rows of a table of `kind` a legal hold keeps, as a condition for a census count
    (binds `{org}`, `{held_ns}`). A chunk-term row by its version: a posting row stores
    `source_uri = ''`, and only `version_id` ties it to a document. An original's row of
    a user's scope only where a stored version of a held document names the original,
    or with `unpublished`, the term `bind_held` answers, a held head not yet published
    or a version stored or not yet settled at such a head's address
    does: the originals the user's step keeps, so the count holds every other upload
    record of the user's in a held namespace; of a namespace's scope, every row but
    those only erasable heads name."""
    if kind == "doc":
        return f"(namespace, source_uri) IN ({HELD_DOCUMENTS_SQL})"
    if kind == "owner_doc":
        return f"(namespace, owner_uri) IN ({HELD_DOCUMENTS_SQL})"
    if kind == "version":
        return (
            "version_id IN (SELECT DISTINCT version_id FROM loom.chunk_terms "
            f"WHERE org = {{org:String}} AND namespace IN {_HELD_NS} AND term = '' "
            f"AND (namespace, source_uri) IN ({HELD_DOCUMENTS_SQL}))"
        )
    if kind == "blob" and user:
        stored = f"(namespace, toString(sha256)) IN ({originals_sql(held=True, stored=True)})"
        named = f"({stored} OR {unpublished})" if unpublished else stored
        return f"(namespace IN {_HELD_NS} AND {named})"
    if kind == "blob":
        return (
            f"(namespace IN {_HELD_NS} AND ((namespace, toString(sha256)) IN "
            f"({originals_sql(held=True)}) OR (namespace, toString(sha256)) NOT IN "
            f"({originals_sql(held=False)})))"
        )
    return "0"


# Tables with no document address whose rows of a held namespace the erasure's step
# computes again from the documents its holds keep (`chunk_ivf.recentre` re-centres
# every cluster of the held namespaces from the rows their holds keep and deletes every
# other generation): a held namespace's rows of them are no residue.
RETRAINED_TABLES = frozenset({"loom.vector_centroids"})


def held_exclusion(
    table: str, scope_type: str, held_ns: Sequence[str] | None, *, unpublished: str = ""
) -> str:
    """` AND NOT (<the rows a legal hold keeps>)` for a document table of a scope with
    held namespaces (binds `{org}`, `{held_ns}`), the held namespaces left out for a table
    of RETRAINED_TABLES, else ''. `unpublished`: the term `bind_held` answered for a census
    that counts a user's upload records."""
    if not held_ns or scope_type == "session":
        return ""
    if table in RETRAINED_TABLES:
        return f" AND namespace NOT IN {_HELD_NS}"
    kind = DOC_FILTER_KINDS.get(table)
    if kind is None or kind == "pending":
        return ""
    kept = held_rows_sql(kind, user=_user(scope_type), unpublished=unpublished)
    return f" AND NOT ({kept})"


async def _unsettled_at(org: str, pairs: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
    """(namespace, source_uri, sha) of the originals and artifacts that the deliveries
    not yet settled at the addresses `pairs` name, any writer's
    (`steps_pg.unsettled_originals_at`): no read with no address. HoldsUnreadable when
    the read fails."""
    if not pairs:
        return []
    from server.erasure.store import steps_pg

    try:
        return await steps_pg.unsettled_originals_at(org, pairs)
    except Exception as e:  # an unread delivery may name an original the hold keeps
        raise HoldsUnreadable(type(e).__name__) from e


# The originals a user's writes of one namespace name that ClickHouse does not store as
# a document version: an unexpired upload, and for an open ingestion job the file it was
# uploaded with, the transcript it reads and the artifact it stored ('' for a job with
# none, which names no original).
_USERS_UNSTORED = (
    "SELECT DISTINCT namespace, sha FROM ("
    "SELECT namespace, toString(sha256) AS sha FROM loom.knowledge_uploads "
    f"WHERE {ORG_UID} AND namespace = {{ns:String}} AND expires_at > now64(3) "
    f"UNION ALL SELECT namespace, {INGESTION_SHAS} AS sha "
    "FROM loom.knowledge_ingestions FINAL "
    f"WHERE {ORG_UID} AND namespace = {{ns:String}} AND state IN {{open:Array(String)}}) "
    "WHERE sha != ''"
)


async def _users_unstored(
    org: str, namespace: str, user_id: str, *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """(namespace, sha) of the originals that the writes of `user_id` in `namespace`
    name while ClickHouse stores no document version of them. Under the ClickHouse
    authority one statement: the user's unexpired uploads and open ingestion jobs.
    Under the Postgres authority one Postgres statement and no ClickHouse one
    (`steps_pg.users_unstored_originals`): the user's deliveries not yet settled, open
    jobs and unexpired uploads. An open job names the file it was uploaded with, the
    transcript it reads and the artifact it stored. Bound by org, user and namespace:
    another user's write, one in another namespace or org, an expired upload, an ended
    job and a settled delivery answer nothing. HoldsUnreadable when the read fails."""
    if pg.enabled():
        from server.erasure.store import steps_pg

        try:
            rows = await steps_pg.users_unstored_originals(org, user_id, namespace)
        except Exception as e:  # an unread write of the user's may name an original to keep
            raise HoldsUnreadable(type(e).__name__) from e
    else:
        bound = {"org": org, "uid": user_id, "ns": namespace, "open": list(OPEN_STATES)}
        rows = await _read(_USERS_UNSTORED, bound, ch=ch)
    return {(str(r["namespace"]), str(r["sha"])) for r in rows}


async def _stored_at(
    org: str, unpublished: Unpublished, *, user: bool, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The originals and artifacts the versions ClickHouse stores at the addresses of
    the `_unpublished` heads name, the scope's and the rest: a document held only through
    such a head is not among the documents ClickHouse lists, so `originals_sql` reads
    none of them. For a user's scope every stored version, the head ClickHouse stores
    there and each older one whose row is still stored; for a namespace's the head
    ClickHouse stores alone. With them, for either scope, those the deliveries not yet
    settled there name, any writer's (`steps_pg.unsettled_originals_at`): versions
    Postgres holds that ClickHouse does not store yet, read first, so a version
    published between the two reads is in one of them. Read after the heads, as
    `held_scope` orders its reads, with one ClickHouse statement per 64 KiB of
    addresses and no read with no such head. HoldsUnreadable when a read fails."""
    heads = (*unpublished.mine, *unpublished.others)
    pairs = sorted({h[:2] for h in heads})
    unsettled = await _unsettled_at(org, pairs)
    return [*await _originals_at(org, pairs, final=not user, ch=ch), *unsettled]


def _named_originals(
    rows: Sequence[Mapping[str, Any]], unpublished: Unpublished
) -> set[tuple[str, str]]:
    """The (namespace, sha) of the originals and artifacts the held documents name: the
    `rows` of `originals_sql(held=True)`, which for a user's scope reads every stored
    version, with those of `_stored_at` where the caller reads them, and those of every
    `_unpublished` head. Each part holds every writer's
    documents, for a user scope too: a hold keeps an original whoever uploaded the same
    bytes. A document step's held scope and a user's census both take the set from here,
    and a user's cut it to the user's own upload records (`_held_uploads`)."""
    named = {(str(r["namespace"]), str(r["sha"])) for r in rows}
    heads = (*unpublished.mine, *unpublished.others)
    return named | {(ns, sha) for ns, _, _, b, a in heads for sha in (b, a) if sha}


class NamespaceHolds(NamedTuple):
    """The active holds of one held namespace, read once for a walk of its catalog
    (`namespace_holds`): what each page of the walk binds (`held_originals_among`)."""

    owners: Mapping[str, str]  # the namespace of the mirror, when the namespace is one
    sets: Mapping[str, HeldSet]  # what the holds cover (`held_sets`)


async def namespace_holds(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> NamespaceHolds:
    """The holds of the held namespace `namespace`. HoldsUnreadable when a read fails."""
    owners = await _owners_of(org, [namespace], ch=ch)
    return NamespaceHolds(owners, await held_sets(org, [namespace], owners=owners, ch=ch))


async def held_originals_among(
    org: str,
    namespace: str,
    shas: Sequence[str],
    holds: NamespaceHolds,
    *,
    ch: _CHClient | None = None,
) -> set[str]:
    """Of the hashes `shas` of one held namespace, the originals and artifacts a
    namespace's scope keeps: those a held head names, one committed in Postgres and not
    yet published (`_unpublished`) or one ClickHouse stores (`originals_sql(held=True)`
    cut to the hashes). Postgres once and first, then ClickHouse with one statement per
    64 KiB of hashes, as `held_scope` orders them: a head published between the two is
    stored at the second. HoldsUnreadable when either cannot be read."""
    unpublished = await _unpublished(
        org, [namespace], (), owners=holds.owners, sets=holds.sets, ch=ch
    )
    rows = await _read(
        originals_sql(held=True, among=True),
        {**held_params(org, [namespace], owners=holds.owners), "shas": sorted(set(shas))},
        ch=ch,
        sliced="shas",
    )
    named = _named_originals(rows, unpublished)
    return {sha for sha in shas if (namespace, sha) in named}


def _held_uploads(
    kept: set[tuple[str, str]], uploaded: Iterable[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Of the originals the held documents name, those an upload record of the user
    names: the list the census count of a user's upload records binds into Postgres,
    and a replay's delete of them."""
    return sorted(kept.intersection(uploaded))


async def held_addresses(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    spellings: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> tuple[list[str], list[tuple[str, str]], list[tuple[str, str]]]:
    """The held namespaces of the scope and every document their holds cover, those a
    Postgres head holds before its row is published too: what a census leaves out. For a
    user scope, also the originals the held documents name that the user's own upload
    records of the held namespaces name (`_held_uploads`, as `held_scope` cuts them),
    whose upload records the user's step keeps. The user's records are read
    first, and the originals the stored versions of any writer's held documents name,
    with the statement `held_scope` reads them with, only for a user who has one, and
    with them those of the versions stored, or not yet settled, at the addresses of the
    heads not yet published (`_stored_at`). A
    namespace's count uses neither, and reads neither. HoldsUnreadable when a read
    fails, that of the upload records too."""
    held_ns, owners = await scope_holders(org, scope_type, scope, ch=ch)
    if not held_ns:
        return [], [], []
    params = held_params(org, held_ns, owners=owners)
    rows = await _read(f"SELECT namespace, source_uri FROM ({HELD_DOCUMENTS_SQL})", params, ch=ch)
    pairs = {(str(r["namespace"]), str(r["source_uri"])) for r in rows}
    user = _user(scope_type)
    unpublished = await _unpublished(org, held_ns, spellings if user else (), owners=owners, ch=ch)
    pairs |= {(ns, uri) for ns, uri, *_ in unpublished.mine}
    originals: list[tuple[str, str]] = []
    uploaded = await _own_postgres_originals(org, str(scope), held_ns) if user else []
    if uploaded:
        named = await _read(originals_sql(held=True, stored=True), params, ch=ch)
        at_owed = await _stored_at(org, unpublished, user=True, ch=ch)
        originals = _held_uploads(_named_originals([*named, *at_owed], unpublished), uploaded)
    return held_ns, sorted(pairs), originals


async def covered_heads(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    before: datetime | None,
    in_force_from: datetime | None,
) -> list[_Head]:
    """The heads of the scope that Postgres holds and `before` covers, the bound of a
    replay after a ClickHouse restore (`steps_pg.covered_heads`): for a user's scope the
    heads the user wrote, for a namespace's those of its namespaces, by each head's own
    times and whatever holds are active, in an org whose record of the holds has a hold
    placed before the bound and not released before `in_force_from`, the second before
    the erasure was requested. The replay reads them at each document step and at its
    record, after the active holds and before any stored version, and hands them to
    `held_scope` as `covered`: no step of that replay commits or deletes a head, so each
    reads the same ones. No read and no head with no bound, as in an erasure's own run,
    and for a session's scope. The bound comes with `in_force_from`: TypeError without
    it. HoldsUnreadable when the read fails."""
    if before is None or scope_type == "session":
        return []
    if in_force_from is None:
        # With none every hold released by now would be left out, and its heads erased.
        raise TypeError("a bound of covered heads comes with the time its holds count from")
    from server.erasure.store import steps_pg

    user = _user(scope_type)
    try:
        rows = await steps_pg.covered_heads(
            org,
            user_id=str(scope) if user else None,
            namespaces=None if user else _scope_namespaces(scope),
            before=before,
            in_force_from=in_force_from,
        )
    except Exception as e:  # an unread head may be a document the erasure waits on
        raise HoldsUnreadable(type(e).__name__) from e
    return [_head_of(r) for r in rows]


def _with_covered(unpublished: Unpublished, covered: Sequence[_Head]) -> Unpublished:
    """`unpublished` with the `covered` heads among the scope's, each address once: an
    address the scope's heads hold stays as read. None is among the rest: the read of
    the owed heads counts as the scope's every head the read of the covered ones
    answers, by the same writer and the same times."""
    if not covered:
        return unpublished
    mine = {head[:2]: head for head in unpublished.mine}
    for head in covered:
        mine.setdefault(head[:2], head)
    return Unpublished(list(mine.values()), unpublished.others)


_RECORDED = "{recorded:Array(Tuple(String, String))}"


async def _naming_recorded(
    params: Mapping[str, Any],
    user_id: str,
    kept: set[tuple[str, str]],
    uploaded: Iterable[tuple[str, str]],
    at_owed: Sequence[Mapping[str, Any]],
    others: Sequence[_Head],
    *,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, str]]:
    """(namespace, source_uri, source name) of the held documents that name an original
    whose upload record of the user the user's step keeps, whoever wrote them: held
    documents of the user's scope, each standing for the record. The records are the
    user's of the held namespaces in both stores, the Postgres ones `uploaded` and the
    ClickHouse ones read here by the key prefix `(org, user_id)`, cut to the kept
    originals `kept` as the held uploads are (`_held_uploads`), so they are exactly the
    records the delete leaves and the census does not count. The documents: those
    ClickHouse lists as held with a stored version that names one of them, read with
    one statement per 64 KiB of them and none with no such record; and of the held
    heads not yet published `others`, those that name one or at whose address a version
    stored or not yet settled names one (`at_owed`, the rows of `_stored_at`). The
    select that compares the hashes carries the bound by the held documents: no index
    covers `blob_path` or `artifact_sha256`, so the key `(org, namespace, source_uri)`
    cuts that read to the held addresses. HoldsUnreadable when a read fails."""
    rows = await _read(
        "SELECT DISTINCT namespace, toString(sha256) AS sha FROM loom.blob_uploads "
        f"WHERE {ORG_UID} AND namespace IN {_HELD_NS}",
        {**params, "uid": user_id},
        ch=ch,
    )
    own = ((str(r["namespace"]), str(r["sha"])) for r in rows)
    recorded = _held_uploads(kept, [*uploaded, *own])
    listed = await _read(
        "SELECT namespace, source_uri, "
        "arrayFirst(x -> startsWith(x, 'source:'), argMax(tags, version)) AS stag "
        f"FROM loom.documents WHERE org = {{org:String}} AND namespace IN {_HELD_NS} "
        "AND (namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents "
        f"WHERE org = {{org:String}} AND namespace IN {_HELD_NS} "
        f"AND (namespace, source_uri) IN ({HELD_DOCUMENTS_SQL}) "
        f"AND ((namespace, blob_path) IN {_RECORDED} "
        f"OR (namespace, artifact_sha256) IN {_RECORDED})) "
        "GROUP BY namespace, source_uri",
        {**params, "recorded": recorded},
        ch=ch,
        sliced="recorded",
    )
    named = {
        (str(r["namespace"]), str(r["source_uri"])): str(r["stag"]).removeprefix("source:")
        for r in listed
    }
    names = set(recorded)
    at = {
        (str(r["namespace"]), str(r["source_uri"]))
        for r in at_owed
        if (str(r["namespace"]), str(r["sha"])) in names
    }
    for ns, uri, name, blob, artifact in others:
        if (ns, uri) in at or (ns, blob) in names or (ns, artifact) in names:
            named.setdefault((ns, uri), name)
    return [(ns, uri, name) for (ns, uri), name in named.items()]


async def held_scope(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    user_id: str = "",
    spellings: Sequence[str] = (),
    holders: tuple[Sequence[str], Mapping[str, str]] | None = None,
    covered: Sequence[_Head] = (),
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> HeldScope:
    """The held documents of the scope, their keys, chunk versions and originals, and
    the originals of the held namespaces the erasure deletes: a tiny read when nothing
    is held, four bounded ones when something is, and for a user two more: the user's
    upload records and, when one names a kept original, the held documents that name
    such an original, one statement per 64 KiB of those records, bound by the held
    addresses. A held document of the scope is one with a row in it, and for a
    user also one that names an original of the user's upload records that the erasure
    keeps, whoever wrote it (`_naming_recorded`): its wait row stands for the record.
    For a namespace the kept
    originals are those the held heads name and the erasable ones those only erasable
    heads name. For a user the kept ones are those every stored version of a held
    document names, and the erasable ones the user's own that none of them names
    (`_own_originals_sql`, and under the Postgres authority the user's upload records
    there); of the kept ones, those the same upload records name are `held_uploads`, the
    list a replay's delete of the user's upload records binds (`_held_uploads`). A
    document held only through a head not yet published keeps, beside what that head
    names, what ClickHouse stores at its address names (`_stored_at`): for a user every
    stored version there, for a namespace the head stored there, kept also where an
    erasable head names the same bytes. At the address of a held head not yet published
    either scope also keeps an original that a delivery not yet settled there names,
    any writer's. For a
    user, another writer's such head that does not name them is a held document of the
    scope where ClickHouse stores a row of the user's at its address, or Postgres a
    delivery not yet settled that the user wrote or that names the user
    (`_unpublished`), and, in a run with no bound, where it names an original of the
    user's upload records or a version stored or not yet settled at its address does. A
    user's scope names the user: TypeError with no `user_id`, as with no spellings.
    `holders`: the scope's `scope_holders`, when the caller already read them.
    `covered`: the heads a replay after a ClickHouse restore read as covered by its
    erasure (`covered_heads`), whatever holds are active. Each is a held document of
    the scope, read as a head not yet published is: with its key and the chunk versions
    stored at its address, and with the originals it names and those the versions
    stored there name kept. Its namespace is a held namespace of the scope, so of that
    namespace's originals only the erasable ones go. An address the active holds also
    keep is one document.
    `before`: a replay's bound, for its record after a ClickHouse restore, where every
    head committed since the restore point is owed again: of the held heads a delivery
    still owes, only those the erasure covered are held documents of the scope
    (`held_unpublished_heads`); the documents ClickHouse lists are held whatever it is,
    and the originals a head left out names stay among the kept ones. Another writer's
    head that does not name the user is a held document of a user's scope whatever its
    times, where a row of the user's is stored at its address, and under the bound not
    for an upload record of the user's alone: the read cannot tell such a head from one
    the erasure did not cover."""
    user = _user(scope_type)
    if user and not user_id:
        # Without it the user's upload records would be read for no user, and both lists
        # built from them would lack the originals only those records name.
        raise TypeError("a user scope's held originals need the user id")
    if holders is None:
        holders = await scope_holders(org, scope_type, scope, ch=ch)
    owners = holders[1]
    held_ns = [*holders[0], *sorted({head[0] for head in covered}.difference(holders[0]))]
    if not held_ns:
        return HeldScope(namespaces=())
    params = _params(org, scope_type, held_ns, spellings, owners)
    # Before the reads of the stored versions: a held head committed before the step is
    # either not published at this read or stored at those below. Read after them, a head
    # published in between would be in neither list, and its original would be erasable.
    unpublished = _with_covered(
        await _unpublished(
            org,
            held_ns,
            spellings if user else (),
            owners=owners,
            before=before,
            ch=ch,
        ),
        covered,
    )
    mine = _in_user_scope(user)
    docs = await _read(
        "SELECT namespace, source_uri, cityHash64(namespace, source_uri) AS k, "
        "arrayFirst(x -> startsWith(x, 'source:'), argMax(tags, version)) AS stag "
        f"FROM loom.documents WHERE org = {{org:String}} AND namespace IN {_HELD_NS} "
        f"AND (namespace, source_uri) IN ({HELD_DOCUMENTS_SQL}){mine} "
        "GROUP BY namespace, source_uri",
        params,
        ch=ch,
    )
    versions = await _read(
        "SELECT DISTINCT version_id FROM loom.chunk_terms "
        f"WHERE org = {{org:String}} AND namespace IN {_HELD_NS} AND term = '' "
        f"AND (namespace, source_uri) IN ({HELD_DOCUMENTS_SQL}){mine}",
        params,
        ch=ch,
    )
    blobs = await _read(originals_sql(held=True, stored=user), params, ch=ch)
    at_owed = await _stored_at(org, unpublished, user=user, ch=ch)
    erasable = await _read(
        _own_originals_sql() if user else originals_sql(held=False),
        {**params, "uid": user_id},
        ch=ch,
    )
    candidates = {(str(r["namespace"]), str(r["sha"])) for r in erasable}
    uploaded = await _own_postgres_originals(org, user_id, held_ns) if user else []
    candidates.update(uploaded)
    found = [
        (str(r["namespace"]), str(r["source_uri"]), str(r["stag"]).removeprefix("source:"))
        for r in docs
    ]
    keys = [int(r["k"]) for r in docs]
    version_ids = [int(r["version_id"]) for r in versions]
    kept = _named_originals([*blobs, *at_owed], unpublished)
    # The held documents ClickHouse did not list among the scope's: those of the scope's
    # heads not yet published and, for a user, those that name an original of the user's
    # upload records. Each address once, with its key and chunk versions read by it.
    joining = [head[:3] for head in unpublished.mine]
    if user:
        heads = unpublished.others if before is None else ()
        joining += await _naming_recorded(params, user_id, kept, uploaded, at_owed, heads, ch=ch)
    known = {(ns, uri) for ns, uri, _ in found}
    fresh: dict[tuple[str, str], str] = {}
    for ns, uri, name in joining:
        if (ns, uri) not in known:
            fresh.setdefault((ns, uri), name)
    if fresh:
        pairs = list(fresh)
        found += [(ns, uri, name) for (ns, uri), name in fresh.items()]
        extra = await _read(
            "SELECT DISTINCT version_id FROM loom.chunk_terms WHERE org = {org:String} "
            "AND term = '' AND (namespace, source_uri) IN "
            "{pairs:Array(Tuple(String, String))}",
            {"org": org, "pairs": pairs},
            ch=ch,
            sliced="pairs",
        )
        version_ids += [int(r["version_id"]) for r in extra]
        keys += await _keys_of(org, pairs, ch=ch)
    return HeldScope(
        namespaces=tuple(held_ns),
        mirrors=tuple(sorted(owners.items())),
        docs=tuple(found),
        doc_keys=tuple(sorted(set(keys))),
        version_ids=tuple(sorted(set(version_ids))),
        held_uploads=tuple(_held_uploads(kept, uploaded)),
        # Less the kept ones: an unpublished held head's original, those of the versions
        # stored or not yet settled at its address, and the Postgres records of the
        # originals the statement left out.
        erasable_blobs=tuple(sorted(candidates - kept)),
    )


async def _keys_of(
    org: str, pairs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[int]:
    """`cityHash64(namespace, source_uri)` of each address, as ClickHouse computes it."""
    rows = await _read(
        "SELECT cityHash64(p.1, p.2) AS k FROM "
        "(SELECT arrayJoin({pairs:Array(Tuple(String, String))}) AS p)",
        {"pairs": list(pairs)},
        ch=ch,
        sliced="pairs",
    )
    return [int(r["k"]) for r in rows]


def exclusion(held: HeldScope) -> DocFilter | None:
    """The `exclude` filter of the held documents, None past one filter's parameters."""
    return held.exclusion(chunks)


# The document graph tables: a namespace's vector rows are in one of them.
GRAPH_TABLES = graph_tables("documents")


def vector_rows_sql(columns: str, where: str, tables: Sequence[str] = GRAPH_TABLES) -> str:
    """`columns` of the document vector rows under `where`, of each of `tables` (every
    graph table unless given), one `UNION ALL` branch each with the predicate inside it."""
    return " UNION ALL ".join(f"SELECT {columns} FROM {t} WHERE {where}" for t in tables)


async def released_have_vectors(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    user_id: str = "",
    ch: _CHClient | None = None,
) -> bool:
    """Whether a vector copy of any of `uris` is stored in the document index's build
    staging table or in a graph table (`CHUNK_COPIES`, read in that order), of `user_id`'s
    chunks only when given (a user's runner deletes no other writer's): whether their
    release needs an index rebuild, which drops them all. A copy only the staging table
    holds counts: the build would move it into a graph table."""
    if not uris:
        return False
    mine = " AND user_id = {uid:String}" if user_id else ""
    where = (
        "org = {org:String} AND namespace = {ns:String} "
        f"AND source_uri IN {{uris:Array(String)}}{mine}"
    )
    params = {"org": org, "ns": namespace, "uris": list(uris), "uid": user_id}
    for tables in CHUNK_COPIES:
        rows = await _read(
            f"SELECT 1 FROM ({vector_rows_sql('source_uri', where, tables)}) LIMIT 1",
            params,
            ch=ch,
            sliced="uris",
        )
        if rows:
            return True
    return False


@dataclass(frozen=True, slots=True)
class ReleaseKeys:
    """What a release runner's steps delete for its documents, read before the first."""

    filter: DocFilter
    versions: Mapping[int, str] = field(default_factory=dict)  # version_id -> source_uri
    # (namespace, sha) -> the documents that name the original: at their heads, or for a
    # user's runner in any stored version. A namespace's runner holds those no other head
    # names; a user's, those no document still held, no other document of the user's and
    # no write of the user's not yet stored as a document version names, whoever else
    # names the bytes.
    originals: Mapping[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)


async def _originals_at(
    org: str, pairs: Sequence[tuple[str, str]], *, final: bool, ch: _CHClient | None
) -> list[dict[str, Any]]:
    """(namespace, source_uri, sha) of the originals and artifacts the documents at the
    addresses `pairs` name: at their heads with `final`, else in every stored version.
    One statement per 64 KiB of addresses, none for no address."""
    return await _read(
        "SELECT namespace, source_uri, sha FROM (SELECT namespace, source_uri, "
        "arrayJoin([blob_path, artifact_sha256]) AS sha "
        f"FROM loom.documents{' FINAL' if final else ''} WHERE org = {{org:String}} "
        "AND (namespace, source_uri) IN {pairs:Array(Tuple(String, String))}) WHERE sha != ''",
        {"org": org, "pairs": list(pairs)},
        ch=ch,
        sliced="pairs",
    )


async def _filter_of(
    org: str,
    docs: Sequence[tuple[str, str]],
    *,
    user_id: str,
    ch: _CHClient | None,
    owners: Mapping[str, str],
    kept: Collection[tuple[str, str]] = (),
    erasable: Collection[tuple[str, str]] | None = None,
) -> tuple[DocFilter | None, dict[int, str], dict[tuple[str, str], tuple[str, ...]]]:
    """The include filter of `docs` (one namespace or several), their chunk-row versions
    and the originals the filter carries; a None filter when a list overflows. Without
    `user_id` the originals are those the heads of `docs` name and no other head does.
    With `user_id` they are those of every stored version of `docs`, an older version's
    too, less those a stored version of another document names that is under an active
    hold or that the user wrote: what keeps an original out of a user's filter is a hold
    or the user, since the user's upload record of it is the user's whoever else names
    the bytes, and under the filter the bytes go only where no other writer needs them
    (`steps_memory._users_own_originals`). `owners`: the namespace of each held mirror
    among the documents' namespaces, for that read of the holds. ClickHouse answers the
    originals, so the caller hands in what it does not store or list as held: `kept`,
    which stay (a release runner's: the originals the held heads not yet published
    name, and for a user's those the versions stored or not yet settled at such heads'
    addresses name and those the user's writes not yet stored name), or `erasable`,
    the only originals the filter may carry (a page's: `HeldScope.erasable_blobs`, with
    the kept ones already taken out)."""
    if not docs:
        empty = include(chunks, (), (), (), ())
        assert empty is not None
        return empty, {}, {}
    keys = await _keys_of(org, docs, ch=ch)
    mine = " AND user_id = {uid:String}" if user_id else ""
    final = "" if user_id else " FINAL"
    pairs = list(docs)
    vrows = await _read(
        "SELECT DISTINCT namespace, source_uri, version_id FROM loom.chunk_terms "
        "WHERE org = {org:String} AND term = '' "
        "AND (namespace, source_uri) IN {pairs:Array(Tuple(String, String))}" + mine,
        {"org": org, "pairs": pairs, "uid": user_id},
        ch=ch,
        sliced="pairs",
    )
    versions = {int(r["version_id"]): str(r["source_uri"]) for r in vrows}
    orows = await _originals_at(org, pairs, final=not user_id, ch=ch)
    originals: dict[tuple[str, str], set[str]] = {}
    for r in orows:
        originals.setdefault((str(r["namespace"]), str(r["sha"])), set()).add(str(r["source_uri"]))
    shared: set[tuple[str, str]] = set()
    if originals:
        # Bytes another document still names stay: for a namespace's runner any other
        # head of the namespace, for a user's a stored version of a document under an
        # active hold or one the user wrote. Only the hashes are bound, a slice at a
        # time: the page's own documents are told apart here, as a bound list of a
        # page's addresses outgrows one form field.
        bound: dict[str, Any] = {"org": org, "held_ns": sorted({ns for ns, _ in originals})}
        writer, naming = "", ""
        if user_id:
            bound = {**held_params(org, bound["held_ns"], owners=owners), "uid": user_id}
            writer = "user_id, "
            naming = (
                " AND (user_id = {uid:String} "
                f"OR (namespace, source_uri) IN ({HELD_DOCUMENTS_SQL}))"
            )
        srows = await _read(
            "SELECT DISTINCT namespace, source_uri, sha FROM (SELECT namespace, source_uri, "
            f"{writer}arrayJoin([blob_path, artifact_sha256]) AS sha FROM loom.documents{final} "
            f"WHERE org = {{org:String}} AND namespace IN {_HELD_NS}) "
            "WHERE sha IN {shas:Array(String)}" + naming,
            {**bound, "shas": sorted({sha for _, sha in originals})},
            ch=ch,
            sliced="shas",
        )
        page = set(pairs)
        shared = {
            (str(r["namespace"]), str(r["sha"]))
            for r in srows
            if (str(r["namespace"]), str(r["source_uri"])) not in page
        }
    owned = {
        k: tuple(sorted(v))
        for k, v in originals.items()
        if k not in shared and k not in kept and (erasable is None or k in erasable)
    }
    f = include(chunks, pairs, keys, list(versions), list(owned))
    return f, versions, owned


async def erasable_pages(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    held: HeldScope,
    *,
    user_id: str = "",
    spellings: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> AsyncIterator[DocFilter]:
    """What the `outside` run of a step left in the held namespaces, a page at a time, each
    as an include filter. For a user, first the erasable originals of the held namespaces
    (`HeldScope.erasable_blobs`) as include filters with no document, each with as many
    lists as one filter binds: an original no stored version of the user's documents
    names is in no address page, and a page of originals runs while the user's document
    rows and upload records, which name the user's own originals, are still stored. Under
    such a filter a document statement matches nothing. Then the unheld documents. Every
    ADDRESS_TABLES table is read, so an address whose only rows left are anchors, marks,
    turn maps or chunk rows is in a page. ClickHouse lists the addresses, and it stores
    no head committed in Postgres and not yet published: a page leaves out the addresses
    of the held documents (`HeldScope.docs`, which hold such a head's), and its filter
    carries, of the originals its documents name, only erasable ones
    (`HeldScope.erasable_blobs`), so never one such a head names, nor one the head
    ClickHouse stores at such a head's address names, nor for a user one any version
    stored there names. A page whose lists
    overflow one filter is halved."""
    user = _user(scope_type)
    if user:
        parts = list(chunks(sorted(set(held.erasable_blobs))))
        for at in range(0, len(parts), HELD_PARAMS):
            page_of_originals = include(
                chunks, (), (), (), [b for part in parts[at : at + HELD_PARAMS] for b in part]
            )
            # Consecutive lists of the sorted originals are cut again into the same lists.
            assert page_of_originals is not None
            yield page_of_originals
    params = _params(org, scope_type, held.namespaces, spellings, dict(held.mirrors))
    held_docs = {(ns, uri) for ns, uri, _ in held.docs}
    erasable = frozenset(held.erasable_blobs)
    page = ERASABLE_PAGE
    after = ("", "")
    while True:
        rows = await _read(
            f"SELECT namespace, source_uri FROM ({scope_addresses_sql(user=user, after=True)}) "
            f"WHERE (namespace, source_uri) NOT IN ({HELD_DOCUMENTS_SQL}) "
            "ORDER BY namespace, source_uri LIMIT {page:UInt32}",
            {**params, "a_ns": after[0], "a_uri": after[1], "page": page},
            ch=ch,
        )
        listed = [(str(r["namespace"]), str(r["source_uri"])) for r in rows]
        if not listed:
            return
        docs = [address for address in listed if address not in held_docs]
        if docs:
            f, _, _ = await _filter_of(
                org,
                docs,
                user_id=user_id if user else "",
                ch=ch,
                owners=dict(held.mirrors),
                erasable=erasable,
            )
            if f is None:
                if page == 1:
                    raise FilterOverflow("one document's keys overflow a filter")
                page = max(1, page // 2)
                continue
            yield f
        if len(listed) < page:
            return
        after = listed[-1]
        page = ERASABLE_PAGE


async def release_keys(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    user_id: str = "",
    ch: _CHClient | None = None,
) -> ReleaseKeys:
    """The include filter of the released documents `docs` of `namespace`, their chunk
    versions (the user's own for a user runner: what its chunk-term step reaches) and the
    originals the filter carries (`_filter_of`: for a namespace's runner those only
    their heads name; for a user's those of every stored version, but one a document
    still held or another document of the user's names).
    A document held again since the leg read its row is left out, so the residue names it
    and its row waits. The held heads of the namespace committed in Postgres and not yet
    published are read first, before any stored version, as `held_scope` reads them: a
    document with such a head at its address is held again, and an original such a head
    names stays, whichever documents name it in ClickHouse. For a user's runner so does
    an original a version stored or not yet settled at such a head's address names
    (`_stored_at`): ClickHouse lists no hold on that address, and another writer's
    version there keeps no original out of the user's filter. A document with a
    delivery not yet settled at its own address that names an original or an artifact
    is held again too, for either runner: ClickHouse does not store that version yet,
    so the filter would lack what it names, and the row waits for the pass after the
    delivery lands. Those deliveries are read before any stored version as well.
    A user's runner then reads, once a call and before any stored version, the
    originals the user's writes of the namespace name that are no stored version yet
    (`_users_unstored`), so a write published between the reads is in one of them.
    Each stays out of the filter, with the user's upload record of it, its catalog row
    and its bytes.
    FilterOverflow past one filter: the caller halves `docs`."""
    owners = await _owners_of(org, [namespace], ch=ch)
    unpublished = await _unpublished(org, [namespace], (), owners=owners, ch=ch)
    heads = (*unpublished.mine, *unpublished.others)
    owed = await _unsettled_at(org, [(namespace, uri) for uri in dict.fromkeys(docs)])
    unstored = await _users_unstored(org, namespace, user_id, ch=ch) if user_id else set()
    held = await _read(
        f"SELECT source_uri FROM ({HELD_DOCUMENTS_SQL}) WHERE source_uri IN {{uris:Array(String)}}",
        {**held_params(org, [namespace], owners=owners), "uris": list(docs)},
        ch=ch,
        sliced="uris",
    )
    still = {str(r["source_uri"]) for r in (*held, *owed)}
    still |= {uri for ns, uri, *_ in heads if ns == namespace}
    free = [(namespace, u) for u in dict.fromkeys(docs) if u not in still]
    at_heads = await _stored_at(org, unpublished, user=True, ch=ch) if user_id else []
    f, versions, originals = await _filter_of(
        org,
        free,
        user_id=user_id,
        ch=ch,
        owners=owners,
        kept=_named_originals(at_heads, unpublished) | unstored,
    )
    if f is None:
        raise FilterOverflow(f"{len(docs)} documents overflow one filter")
    return ReleaseKeys(filter=f, versions=versions, originals=originals)
