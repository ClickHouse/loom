"""Every statement of the link target checks (docs/architecture/links.md#target-checks): the
new-links pages over `loom.item_links` and the rows of `loom.link_target_checks`.

Each filters on `(org, namespace)`, the prefix of both tables' keys, and binds a key cursor
column by column (`key_range.after_key_sql`): key analysis does not prune by a tuple
comparison, so a late page would read from the start of its namespace. The two FINAL page
reads pin one thread in blocks of the page size, since FINAL reads ahead across the whole
selected range, a block per thread and per part, before the LIMIT applies. Every page read
turns the query condition cache off: a fence or a crash re-runs a page over the same parts,
and a page the cache answered short would end a walk early. So does the erasure fence's
read (`linked_keys`), a decision statement: a short answer would withdraw check rows whose
link still exists.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.core import ch_params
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
    "version",
)
_NS: Final = "org = {org:String} AND namespace = {ns:String}"
_LINK_SELECT: Final = (
    "SELECT owner_uri, asserter, relation, to_key, from_key, to_address, removed, version, "
    "agent, user_id, session_id, actor, source_class"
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
    )


def backfill_sql(n: int) -> str:
    """`backfill_links`' statement for pages of `n`."""
    return (
        f"{_LINK_SELECT} FROM {LINK_TABLE} FINAL WHERE {_NS} "
        f"AND {after_key_sql(_LINK_ORDER, _LINK_TYPES)} AND {_SOURCE_ASSERTED} "
        "AND version < {before:UInt64} AND removed = 0 "
        f"ORDER BY {', '.join(_LINK_ORDER)} LIMIT {{n:UInt32}} {_pinned(n)}"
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
    rows = await (ch or _default_client()).query_all(
        backfill_sql(n),
        params={"org": org, "ns": namespace, "before": before, "n": n, **after_key_params(after)},
    )
    return [_end(org, namespace, r) for r in rows]


NEW_LINKS: Final = (
    f"{_LINK_SELECT} FROM {LINK_TABLE} WHERE {_NS} "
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
    rows = await (ch or _default_client()).query_all(
        NEW_LINKS,
        params={
            "org": org,
            "ns": namespace,
            "after_version": after[0],
            "settled": settled,
            "after": tuple(after),
            "n": n,
        },
    )
    return [_end(org, namespace, r) for r in rows]


async def owner_sources(
    org: str, namespace: str, owners: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """owner -> the name of the source that wrote it, from its derivation record; an
    owner of no source maps to '' or is absent. One keyed read per form field's worth of
    owners."""
    client = ch or _default_client()
    out: dict[str, str] = {}
    for part in ch_params.chunks(sorted(set(owners))):
        rows = await client.query_all(
            f"SELECT source_uri, source_name FROM {DERIVATION_TABLE} FINAL WHERE {_NS} "
            "AND source_uri IN {owners:Array(String)} LIMIT {n:UInt32}",
            params={"org": org, "ns": namespace, "owners": part, "n": len(part)},
        )
        out |= {str(r["source_uri"]): str(r["source_name"]) for r in rows}
    return out


def check_page_sql(n: int, *, sources: bool) -> str:
    """`check_page`'s statement for pages of `n`, with the source fragment or without."""
    of_sources = " AND source_name IN {sources:Array(String)}" if sources else ""
    return (
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL WHERE {_NS} "
        f"AND {after_key_sql(_CHECK_ORDER, _CHECK_TYPES)}{of_sources} "
        f"ORDER BY {', '.join(_CHECK_ORDER)} LIMIT {{n:UInt32}} {_pinned(n)}"
    )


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
    params: dict[str, Any] = {"org": org, "ns": namespace, "n": n, **after_key_params(after)}
    if sources:
        params["sources"] = list(sources)
    rows = await (ch or _default_client()).query_all(
        check_page_sql(n, sources=bool(sources)), params=params
    )
    return [dict(r) for r in rows]


LINKED_KEYS: Final = (
    f"SELECT DISTINCT {', '.join(_LINK_ORDER)} FROM {LINK_TABLE} WHERE {_NS} "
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
        rows = await client.query_all(
            LINKED_KEYS,
            params={"org": org, "ns": namespace, "keys": part, "n": len(part)},
            settings=decision_settings(),
        )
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
    f"DELETE FROM {TABLE} WHERE {_NS} "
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
        await client.execute(DELETE_KEYS, {"org": org, "ns": namespace, "keys": part})


async def insert(rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One statement of check rows: `link_checks.check_row` and `tombstone_row` rows at
    their link's version, or rows `check_page` read, rewritten at the version read."""
    if rows:
        await (ch or _default_client()).insert(TABLE, [dict(r) for r in rows])
