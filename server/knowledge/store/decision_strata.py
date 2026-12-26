"""loom.decision_strata: a namespace's measurement tasks of mined decisions
(`server.knowledge.app.decision_strata`, docs/features/memory/decision-strata.md).

Every statement of the table is here, and the three reads a draw takes its documents by:
`document_candidates` over the live documents a list scans, `linked_addresses` over the
link ends of the documents it sampled, and `documents_at` over the documents those ends
name. Each takes the namespaces' own rows the request's label condition keeps (`_names`;
a link copies the label columns of the item that states it), and both document reads
leave out the copies the caller's `exclude` term withholds: a draw never takes a document
or follows a link its caller's list leaves out. Every read of the table binds the org, the
namespace and the task, selects named columns and reads `FINAL` without merging across
partitions: every row of a task carries its `expires_at`, so a task lies in one part. A
row is inserted without `ts` and `version`, which the column defaults stamp.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import ch, ch_params, label_scope
from server.core.repo_base import query_all_sliced
from server.knowledge.domain.decision_strata import ORIGIN_KEYS
from server.knowledge.domain.kinds import created_date_kinds
from server.knowledge.domain.source_fields import created_sql
from server.knowledge.store.documents import excluded_sql, list_filters_sql

TABLE: Final = "loom.decision_strata"
# A task's rows share one monthly part.
FINAL_SETTINGS: Final = {"do_not_merge_across_partitions_select_final": 1}
# Each row names its identity, its writer and its expiry; the insert refuses one without.
REQUIRED: Final = frozenset(
    {
        "org",
        "namespace",
        "task_id",
        "row_kind",
        "item_id",
        "labeller",
        "actor",
        "source_class",
        "user_id",
        "expires_at",
    }
)
# Every column a task or item row is written with and read back by: a row that replaces
# another copies each of them.
COLUMNS: Final = (
    "task_id",
    "row_kind",
    "item_id",
    "labeller",
    "item_kind",
    "origin",
    "item_namespace",
    "source_uri",
    "revision",
    "source_name",
    "set_id",
    "per_item",
    "memory_id",
    "memory_key",
    "body",
    "state",
    "actor",
    "source_class",
    "agent",
    "user_id",
    "session_id",
    "expires_at",
)
# Each column a task or item row may leave at its default, with that default: every row of
# one insert is built over them, so each names the same columns (the client takes the
# column list from the first row).
BLANK: Final = {
    "item_id": "",
    "labeller": "",
    "item_kind": "",
    "origin": "",
    "item_namespace": "",
    "source_uri": "",
    "revision": 0,
    "source_name": "",
    "set_id": "",
    "per_item": 0,
    "memory_id": "",
    "memory_key": "",
    "body": "",
    "state": "",
}
_SCOPE: Final = "org = {org:String} AND namespace = {ns:String}"
_TASK_ROWS: Final = f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL WHERE {_SCOPE} AND"
# The open task first, then the newest drawn.
_LATEST: Final = (
    f"{_TASK_ROWS} row_kind = 'task'"
    " ORDER BY state = 'open' DESC, expires_at DESC, task_id DESC LIMIT 1"
)
_TASK: Final = f"{_TASK_ROWS} task_id = {{task:String}} AND row_kind = 'task' LIMIT 1"
_ITEMS: Final = (
    f"{_TASK_ROWS} task_id = {{task:String}} AND row_kind = 'item' AND item_id > {{after:String}}"
    " ORDER BY item_id LIMIT {lim:UInt32}"
)
# Per origin and storing namespace: the items drawn of each kind, and every item's address.
_PROGRESS: Final = f"""
SELECT origin, item_namespace,
       countIf(item_kind = 'precision') AS precision_drawn,
       countIf(item_kind = 'labelling' AND set_id = item_id) AS documents_drawn,
       countIf(item_kind = 'labelling' AND set_id != item_id) AS linked_drawn,
       groupArray(source_uri) AS uris
FROM {TABLE} FINAL
WHERE {_SCOPE} AND task_id = {{task:String}} AND row_kind = 'item'
GROUP BY origin, item_namespace"""
# The origin keys' values of a document, as `lineage.origin_of` reads them.
_ORIGIN_VALUES: Final = ", ".join(f"JSONExtractString(metadata, '{k}') AS {k}" for k in ORIGIN_KEYS)
_SOURCE_NAME: Final = "JSONExtractString(metadata, 'source_name')"
_CREATED: Final = created_sql("metadata")
# A document's item time, as a lineage edge holds it (`lineage.item_time_of`): a meeting
# copy's start when it records one, else its source date (`dated_at`). Both samples of a
# rule take their window by it.
_ITEM_TIME: Final = (
    "if(JSONExtractString(metadata, 'source_kind') IN {created_kinds:Array(String)}"
    f" AND {_CREATED} IS NOT NULL, {_CREATED}, dated_at)"
)
# The live documents of the namespaces (`/*names*/`) and sources with their item time in
# the window, each with its source and origin keys, in the draw's hash order; `LIMIT BY`
# gives each value tuple of the origin keys its own first rows, so a small origin is never
# crowded out by a large one.
_CANDIDATES: Final = f"""
SELECT namespace, source_uri, {_SOURCE_NAME} AS source_name, {_ORIGIN_VALUES},
       cityHash64({{seed:UInt64}}, namespace, source_uri) AS h
FROM loom.documents FINAL
WHERE org = {{org:String}} AND /*names*/
  AND {_SOURCE_NAME} IN {{sources:Array(String)}}
  AND {_ITEM_TIME} BETWEEN {{since:DateTime64(3)}} AND {{until:DateTime64(3)}}/*where*/
ORDER BY h, namespace, source_uri
LIMIT {{per:UInt32}} BY {", ".join(ORIGIN_KEYS)}"""


def _cut(address: str) -> str:
    """`address` before its first `#`, trimmed of spaces and lower-cased: every spelling
    of one canonical address (`addresses.canonical`) cuts to the same text."""
    return f"lowerUTF8(trimBoth(splitByChar('#', {address})[1]))"


# The live documents of the namespace (`/*names*/`) and sources whose address cuts as one
# of the addresses does: every document at one of them, and others the caller tells apart
# by the address key. One scan: the addresses are bound whole, in as many form fields as
# they take (`ch_params.bound_rows`).
_AT: Final = f"""
SELECT namespace, source_uri, {_SOURCE_NAME} AS source_name, {_ORIGIN_VALUES}
FROM loom.documents FINAL
WHERE org = {{org:String}} AND /*names*/
  AND {_SOURCE_NAME} IN {{sources:Array(String)}} AND superseded_at IS NULL
  AND {_cut("source_uri")} IN (SELECT {_cut("address")} FROM (/*addresses*/))/*where*/"""
# The other ends of the live links one of the namespace's own items (`/*names*/`) asserts
# at each key, items only (an entity end names no document), each pair once, in the draw's
# hash order.
_LINKED: Final = """
SELECT end_key, other_key, other_address
FROM loom.item_link_ends FINAL
WHERE org = {org:String} AND end_key IN {keys:Array(UInt64)} AND /*names*/
  AND removed = 0 AND NOT startsWith(other_address, 'entity:')
GROUP BY end_key, other_key, other_address
ORDER BY end_key, cityHash64({seed:UInt64}, {ns:String}, other_address), other_address
LIMIT {per:UInt32} BY end_key"""


async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
    """Insert `rows` as built; the column defaults stamp `ts` and `version`."""
    await ch.get_client().insert(TABLE, list(rows), required_columns=REQUIRED)


async def latest_task(org: str, namespace: str) -> dict[str, Any] | None:
    """The namespace's open task row, else its newest closed one; None for none. A draw
    decides by it whether a task is open, right after another call wrote one, so it is a
    decision read with sequential consistency."""
    with ch.own_write_reads(), ch.decision_reads():
        rows = await ch.get_client().query_all(
            _LATEST, {"org": org, "ns": namespace}, settings=dict(FINAL_SETTINGS)
        )
    return rows[0] if rows else None


async def task(org: str, namespace: str, task_id: str) -> dict[str, Any] | None:
    """The namespace's task row of `task_id`; None for a task of another namespace or none.
    A get or a close decides by it whether the task exists and a close whether it writes,
    so it is a decision read with sequential consistency."""
    with ch.own_write_reads(), ch.decision_reads():
        rows = await ch.get_client().query_all(
            _TASK, {"org": org, "ns": namespace, "task": task_id}, settings=dict(FINAL_SETTINGS)
        )
    return rows[0] if rows else None


async def items_page(
    org: str, namespace: str, task_id: str, *, after: str, limit: int
) -> list[dict[str, Any]]:
    """At most `limit` item rows of the task past item id `after`, in item id order. A
    draw answers by it right after its insert, so it reads with sequential consistency."""
    with ch.own_write_reads():
        return await ch.get_client().query_all(
            _ITEMS,
            {"org": org, "ns": namespace, "task": task_id, "after": after, "lim": limit},
            settings=dict(FINAL_SETTINGS),
        )


async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
    """Per origin and storing namespace: `precision_drawn`, `documents_drawn`,
    `linked_drawn`, and `uris`, the address of every item. A draw answers by it right
    after its insert, so it reads with sequential consistency."""
    with ch.own_write_reads():
        return await ch.get_client().query_all(
            _PROGRESS,
            {"org": org, "ns": namespace, "task": task_id},
            settings=dict(FINAL_SETTINGS),
        )


async def _names(org: str, namespaces: Sequence[str], params: dict[str, Any]) -> str:
    """The namespace condition of a draw's document read: the request's label condition
    over the rows of `namespaces` themselves, no shadow's, its values set in `params`. A
    row whose removal lapsed for the caller is left out, as `knowledge.list` leaves it out."""
    scope = label_scope.without_shadows(await label_scope.scope(org, namespaces))
    return label_scope.namespaces_sql(scope, params)


async def document_candidates(
    org: str,
    namespaces: Sequence[str],
    sources: Sequence[str],
    *,
    seed: int,
    per: int,
    since: datetime,
    until: datetime,
    exclude: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """The live documents of `namespaces` written by one of `sources` whose item time
    (`_ITEM_TIME`) is within [since, until] (naive UTC), as `knowledge.list` scans them under
    either authority and the request's label condition (`_names`), less those `exclude`
    leaves out (`documents.excluded_sql`), each with its `source_name`, its `ORIGIN_KEYS`
    values and `h`, its place in the hash order of `seed`: in that order, at most `per`
    for each value tuple of the origin keys."""
    if not namespaces or not sources:
        return []
    params: dict[str, Any] = {
        "org": org,
        "sources": list(sources),
        "seed": seed,
        "per": per,
        "created_kinds": list(created_date_kinds()),
        "since": since,
        "until": until,
    }
    names = await _names(org, namespaces, params)
    where = list_filters_sql(
        params, include_superseded=False, tag_filter=None, tags_none=(), dated=None
    )
    where += excluded_sql(params, exclude)
    sql = _CANDIDATES.replace("/*names*/", names).replace("/*where*/", where)
    return await ch.get_client().query_all(sql, params)


async def documents_at(
    org: str,
    namespace: str,
    sources: Sequence[str],
    addresses: Sequence[str],
    *,
    exclude: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """The live documents of `namespace` written by one of `sources` whose address is a
    spelling of one of `addresses` (canonical), each with its `source_name` and its
    `ORIGIN_KEYS` values; also some that only cut alike (`_cut`), which the caller tells
    apart by the address key. Only rows the request's label condition keeps (`_names`)
    and `exclude` does not leave out. One statement, which scans the namespace once; none
    for no address."""
    if not addresses or not sources:
        return []
    params: dict[str, Any] = {"org": org, "sources": list(sources)}
    names = await _names(org, [namespace], params)
    bound = ch_params.bound_rows(
        params, "addresses", ("address",), ("String",), [(a,) for a in addresses]
    )
    sql = (
        _AT.replace("/*names*/", names)
        .replace("/*addresses*/", bound)
        .replace("/*where*/", excluded_sql(params, exclude))
    )
    return await ch.get_client().query_all(sql, params)


async def linked_addresses(
    org: str, namespace: str, keys: Sequence[int], *, seed: int, per: int
) -> list[dict[str, Any]]:
    """For each address key of `keys`, the items at the other end of the live links an
    item of `namespace` asserts there, in either direction, of the rows the request's
    label condition keeps (`_names`): rows of `end_key`, `other_key` and `other_address`
    (canonical), at most `per` a key, in the hash order of `seed`."""
    if not keys:
        return []
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": list(keys),
        "seed": seed,
        "per": per,
    }
    names = await _names(org, [namespace], params)
    return await query_all_sliced(
        ch.get_client(), _LINKED.replace("/*names*/", names), params, "keys"
    )
