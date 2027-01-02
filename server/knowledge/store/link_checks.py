"""Every statement of the link target checks (docs/architecture/links.md#target-checks): the
new-links pages over `loom.item_links`, the rows of `loom.link_target_checks`, and the
unresolved-reference report over them.

Each filters on `(org, namespace)`, the prefix of both tables' keys, and takes its
namespace term from the current request's label scope (`label_scope.filled`). A read that
resolves versions (a FINAL read, the report) takes the whole condition (`/*label*/`), so
the report leaves out the check rows the admin's scope hides. The tail's raw link versions,
the erasure fence's read and its delete take the names alone (`/*key*/`): they must reach
every version of a key whatever a caller may read. The holder namespaces are a raw read
under the whole condition, each version judged by its own columns: a superset of the
holders of the rows the scope admits, which the report judges again. The worker has no
caller, so each of its statements reads the plain namespace term.

Each binds a key cursor column by column (`key_range.after_key_sql`): key analysis does not
prune by a tuple comparison, so a late page would read from the start of its namespace.
The two FINAL page reads pin one thread in blocks of the page size, since FINAL reads ahead
across the whole selected range, a block per thread and per part, before the LIMIT
applies. Every page read turns the query condition cache off: a fence or a crash re-runs a
page over the same parts, and a page the cache answered short would end a walk early. So
does the erasure fence's read (`linked_keys`), a decision statement: a short answer would
withdraw check rows whose link still exists.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.core import ch_params, label_scope, request_work
from server.core.ch import decision_settings
from server.core.key_range import after_key_params, after_key_sql
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.item_links import DERIVATION_TABLE, LINK_TABLE
from server.knowledge.domain.link_checks import (
    SKIPPED_ASSERTERS,
    TABLE,
    CheckKey,
    LinkEnd,
    LinkKey,
    TailKey,
)
from server.settings.catalog import UNRESOLVED_SAMPLES_CEILING

# Every column of the table: a row as `link_checks.check_row` builds it and `check_page`
# reads it.
COLUMNS: Final = (
    "org",
    "namespace",
    "source_name",
    "owner_uri",
    "asserter",
    "relation",
    "to_key",
    "from_key",
    "to_address",
    "scheme",
    "container",
    "state",
    "holders",
    "mirrored",
    "link_version",
    "checked_at",
    "removed",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "label_set_id",
    "reach_removed",
    "holder_removed",
    "version",
)
# The rows of the namespace the label scope admits, where versions are resolved (`fill`'s
# `/*label*/`).
_NS: Final = "org = {org:String} AND /*label*/"
# Every version of the namespace's keys, whatever a caller may read (`fill`'s `/*key*/`).
_NS_KEYS: Final = "org = {org:String} AND /*key*/"
_LINK_SELECT: Final = (
    "SELECT owner_uri, asserter, relation, to_key, from_key, to_address, removed, version, "
    "agent, user_id, session_id, actor, source_class, label_set_id, reach_removed"
)
# Links an agent or a person asserted get no check row (literals of the domain's constant).
_SOURCE_ASSERTED: Final = " AND ".join(
    f"NOT startsWith(asserter, '{prefix}')" for prefix in SKIPPED_ASSERTERS
)
_LINK_ORDER: Final = ("owner_uri", "asserter", "relation", "to_key", "from_key")
_LINK_TYPES: Final = ("String", "String", "String", "UInt64", "UInt64")
_CHECK_ORDER: Final = ("source_name", *_LINK_ORDER)
_CHECK_TYPES: Final = ("String", *_LINK_TYPES)
_LINK_TUPLE: Final = "Tuple(String, String, String, UInt64, UInt64)"
_CHECK_TUPLE: Final = "Tuple(String, String, String, String, UInt64, UInt64)"
_NO_CONDITION_CACHE: Final = "use_query_condition_cache = 0"


def _pinned(n: int) -> str:
    """The settings of a FINAL page of `n` rows: one thread, blocks of `n`, written as
    integer literals (`n` is a module constant, never a request's value)."""
    return f"SETTINGS max_threads = 1, max_block_size = {int(n)}, {_NO_CONDITION_CACHE}"


def _end(org: str, namespace: str, r: Mapping[str, Any]) -> LinkEnd:
    return LinkEnd(
        org=org,
        namespace=namespace,
        owner_uri=str(r["owner_uri"]),
        asserter=str(r["asserter"]),
        relation=str(r["relation"]),
        to_key=int(r["to_key"]),
        from_key=int(r["from_key"]),
        to_address=str(r["to_address"]),
        link_version=int(r["version"]),
        removed=bool(int(r["removed"])),
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
        actor=str(r["actor"]),
        source_class=str(r["source_class"]),
        label_set_id=int(r["label_set_id"]),
        reach_removed=tuple(str(e) for e in r["reach_removed"]),
    )


async def _filled(sql: str, params: dict[str, Any], org: str, namespace: str) -> str:
    """`sql` with the label scope's condition of `namespace` at each of its places, `org`
    and every value of the condition bound in `params`. The statement scans the namespace
    by its names, so the request's store figures are held back by the scope
    (`request_work.decided_scope`) before it is built."""
    params["org"] = org
    label = await request_work.decided_scope(org, [namespace])
    return label_scope.fill(sql, label, params)


_BACKFILL: Final = (
    f"{_LINK_SELECT} FROM {LINK_TABLE} FINAL WHERE {_NS} "
    f"AND {after_key_sql(_LINK_ORDER, _LINK_TYPES)} AND {_SOURCE_ASSERTED} "
    "AND version < {before:UInt64} AND removed = 0 "
    f"ORDER BY {', '.join(_LINK_ORDER)} LIMIT {{n:UInt32}} "
)


async def backfill_links(
    org: str,
    namespace: str,
    *,
    after: LinkKey,
    before: int,
    n: int,
    ch: _CHClient | None = None,
) -> list[LinkEnd]:
    """The current version of each live, source-asserted link of the namespace older than
    `before`, in key order after `after`, `n` at most: a namespace's first visit walks its
    links this way, so a page reads a small multiple of `n` rows however many the namespace
    holds. A retracted link is left out: before the first visit no check row exists to
    tombstone."""
    params: dict[str, Any] = {"before": before, "n": n, **after_key_params(after)}
    sql = await _filled(_BACKFILL + _pinned(n), params, org, namespace)
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [_end(org, namespace, r) for r in rows]


NEW_LINKS: Final = (
    f"{_LINK_SELECT} FROM {LINK_TABLE} WHERE {_NS_KEYS} "
    "AND version >= {after_version:UInt64} AND version < {settled:UInt64} "
    f"AND (version, {', '.join(_LINK_ORDER)}) > "
    "{after:Tuple(UInt64, String, String, String, UInt64, UInt64)} "
    f"AND {_SOURCE_ASSERTED} "
    f"ORDER BY version, {', '.join(_LINK_ORDER)} LIMIT {{n:UInt32}} "
    f"SETTINGS {_NO_CONDITION_CACHE}"
)


async def new_links(
    org: str,
    namespace: str,
    *,
    after: TailKey,
    settled: int,
    n: int,
    ch: _CHClient | None = None,
) -> list[LinkEnd]:
    """The raw row versions of the namespace's source-asserted links after the cursor
    `after` and older than `settled`, in (version, key) order, `n` at most, tombstones
    too. The cursor's version is bound on its own, so the `version` minmax index skips
    every granule that holds no row in the range; the tuple only orders within them."""
    params: dict[str, Any] = {
        "after_version": after[0],
        "settled": settled,
        "after": tuple(after),
        "n": n,
    }
    sql = await _filled(NEW_LINKS, params, org, namespace)
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [_end(org, namespace, r) for r in rows]


OWNER_SOURCES: Final = (
    f"SELECT source_uri, source_name FROM {DERIVATION_TABLE} FINAL WHERE {_NS} "
    "AND source_uri IN {owners:Array(String)} LIMIT {n:UInt32}"
)


async def owner_sources(
    org: str, namespace: str, owners: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """owner -> the name of the source that wrote it, from its derivation record; an
    owner of no source maps to '' or is absent. One keyed read per form field's worth of
    owners."""
    client = ch or _default_client()
    out: dict[str, str] = {}
    for part in ch_params.chunks(sorted(set(owners))):
        params: dict[str, Any] = {"owners": part, "n": len(part)}
        sql = await _filled(OWNER_SOURCES, params, org, namespace)
        rows = await client.query_all(sql, params=params)
        out |= {str(r["source_uri"]): str(r["source_name"]) for r in rows}
    return out


_CHECK_PAGE: Final = (
    f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL WHERE {_NS} "
    f"AND {after_key_sql(_CHECK_ORDER, _CHECK_TYPES)}"
)
_CHECK_PAGE_ORDER: Final = f" ORDER BY {', '.join(_CHECK_ORDER)} LIMIT {{n:UInt32}} "


async def check_page(
    org: str,
    namespace: str,
    *,
    after: CheckKey,
    n: int,
    sources: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The current version of the next `n` check rows of the namespace after `after`, in
    key order, every state and tombstones too, each with its `version`, which a rewrite
    of the row keeps; of `sources` alone when given (a fixed fragment, the names chosen
    by the pass). A stale unmerged version never comes first."""
    params: dict[str, Any] = {"n": n, **after_key_params(after)}
    of_sources = ""
    if sources:
        params["sources"] = list(sources)
        of_sources = " AND source_name IN {sources:Array(String)}"
    sql = await _filled(
        _CHECK_PAGE + of_sources + _CHECK_PAGE_ORDER + _pinned(n), params, org, namespace
    )
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [dict(r) for r in rows]


LINKED_KEYS: Final = (
    f"SELECT DISTINCT {', '.join(_LINK_ORDER)} FROM {LINK_TABLE} WHERE {_NS_KEYS} "
    f"AND ({', '.join(_LINK_ORDER)}) IN {{keys:Array({_LINK_TUPLE})}} "
    "LIMIT {n:UInt32}"
)


async def linked_keys(
    org: str, namespace: str, keys: Sequence[LinkKey], *, ch: _CHClient | None = None
) -> set[LinkKey]:
    """Those of `keys` with a row in `item_links`, a tombstone too: the erasure fence's
    read of what an erasure step left, a decision statement (`decision_settings`). One
    read per form field's worth of keys."""
    client = ch or _default_client()
    out: set[LinkKey] = set()
    for part in ch_params.chunks(sorted(set(keys))):
        params: dict[str, Any] = {"keys": part, "n": len(part)}
        sql = await _filled(LINKED_KEYS, params, org, namespace)
        rows = await client.query_all(sql, params=params, settings=decision_settings())
        out |= {
            (
                str(r["owner_uri"]),
                str(r["asserter"]),
                str(r["relation"]),
                int(r["to_key"]),
                int(r["from_key"]),
            )
            for r in rows
        }
    return out


DELETE_KEYS: Final = (
    f"DELETE FROM {TABLE} WHERE {_NS_KEYS} "
    f"AND ({', '.join(_CHECK_ORDER)}) IN {{keys:Array({_CHECK_TUPLE})}} "
    "SETTINGS lightweight_deletes_sync = 2"
)


async def delete_keys(
    org: str, namespace: str, keys: Sequence[CheckKey], *, ch: _CHClient | None = None
) -> None:
    """Delete every version of each check row of `keys` (a lightweight delete), whose
    link an erasure removed while a page was written: the delete waits for every replica,
    so the erasure's census after it counts none."""
    client = ch or _default_client()
    for part in ch_params.chunks(sorted(set(keys))):
        params: dict[str, Any] = {"keys": part}
        await client.execute(await _filled(DELETE_KEYS, params, org, namespace), params)


async def insert(rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One statement of check rows: `link_checks.check_row` and `tombstone_row` rows at
    their link's version, or rows `check_page` read, rewritten at the version read."""
    if rows:
        await (ch or _default_client()).insert(TABLE, [dict(r) for r in rows])


# not a setting: the distinct holder namespaces the caller reads that one report judges; a
# target held only past them counts unresolved
HOLDER_SCAN_MAX: Final = 1_000
HOLDER_NAMESPACES: Final = (
    f"SELECT DISTINCT arrayJoin(holders) AS h FROM {TABLE} WHERE {_NS} "
    "AND h > {after:String} ORDER BY h LIMIT {n:UInt32}"
)


async def holder_namespaces(
    org: str, namespace: str, *, n: int, after: str = "", ch: _CHClient | None = None
) -> list[str]:
    """The ordinary namespaces any check row of the namespace names as a holder, sorted,
    those after `after`, `n` at most: a page, the next one read after its last name. Raw
    rows, without FINAL, each version the label scope admits: a superset is enough, since
    the caller's reach of each decides which count and the report judges each row again."""
    params: dict[str, Any] = {"n": n, "after": after}
    sql = await _filled(HOLDER_NAMESPACES, params, org, namespace)
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [str(r["h"]) for r in rows]


# A namespace the caller reads holds the target.
_HELD: Final = "hasAny(holders, {readable:Array(String)})"
# Under a scope that hides rows of a readable holder (`hidden`, its entries the caller does
# not hold), a holder resolves a link only when no row holding the target carries one of
# them; with the removals unread (`strict`), only when none carries any entry. A plain
# holding row leaves its namespace's entries out of `holder_removed`.
_HELD_UNHIDDEN: Final = (
    f"({_HELD} AND (empty(holder_removed) "
    "OR (NOT {strict:Bool} AND NOT hasAny(holder_removed, {hidden:Array(String)}))))"
)


def _report(held: str) -> str:
    """The report statement, a target counting as held where `held` is true.

    A link counts unresolved when its scheme is not declared unresolvable and its target is
    not held: a target held only in a mirror has no holder. The window totals count every
    group of a source, those LIMIT BY leaves out too. The samples' parametric bound must be
    a literal: the code's ceiling, never a caller's value. It keeps the first distinct
    addresses the read meets, and `arraySlice` applies the setting to them sorted, so a
    group with more than the ceiling lists any of its addresses and can list others on the
    next read. No check time is read: the worker looks up again only the rows no namespace
    holds, so a row's `checked_at` moves for a target missing everywhere and stays for one
    held only outside the caller's reach."""
    unresolved = f"state != 'unresolvable' AND NOT {held}"
    return (
        "SELECT source_name, relation, scheme, container, links, unresolved, unresolvable, "
        "samples, sum(links) OVER s AS s_links, sum(unresolved) OVER s AS s_unresolved, "
        "sum(unresolvable) OVER s AS s_unresolvable, count() OVER s AS s_groups FROM ("
        "SELECT source_name, relation, scheme, container, count() AS links, "
        "countIf(state = 'unresolvable') AS unresolvable, "
        f"countIf({unresolved}) AS unresolved, arraySlice(arraySort(groupUniqArrayIf("
        f"{int(UNRESOLVED_SAMPLES_CEILING)})(to_address, {unresolved})), 1, {{samples:UInt32}}) "
        f"AS samples FROM {TABLE} FINAL WHERE {_NS} AND removed = 0 "
        "AND source_name IN {sources:Array(String)} "
        "GROUP BY source_name, relation, scheme, container) "
        "WINDOW s AS (PARTITION BY source_name) "
        "ORDER BY source_name, unresolved DESC, unresolvable DESC, relation, scheme, container "
        "LIMIT {groups:UInt32} BY source_name"
    )


async def report(
    org: str,
    namespace: str,
    sources: Sequence[str],
    readable: Sequence[str],
    *,
    hidden: Sequence[str] = (),
    strict: bool = False,
    samples: int,
    groups: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per source of `sources`, its `groups` (relation, scheme, container) with the most
    unresolved links, each with its counts and up to `samples` distinct unresolved target
    addresses, and on every row the source's totals over all its groups (`s_links`,
    `s_unresolved`, `s_unresolvable`, `s_groups`). A link is unresolved when no namespace
    of `readable` holds its target, and with `hidden` entries or `strict` when the rows
    holding it carry a removal the caller's scope hides (`_HELD_UNHIDDEN`). A check row the
    caller's label scope hides is in no count. FINAL: a recheck writes a second version of
    a row, which would otherwise count twice."""
    params: dict[str, Any] = {
        "sources": list(sources),
        "readable": list(readable),
        "samples": samples,
        "groups": groups,
    }
    held = _HELD
    if hidden or strict:
        held = _HELD_UNHIDDEN
        params |= {"hidden": sorted(hidden), "strict": strict}
    sql = await _filled(_report(held), params, org, namespace)
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [dict(r) for r in rows]
