"""loom.decision_strata: a namespace's measurement tasks of mined decisions
(`server.knowledge.app.decision_strata`, docs/features/memory/decision-strata.md).

Every statement of the table is here, and the two reads a draw takes its documents by:
`document_candidates` over the live documents a list scans, and `linked_addresses` over
the link ends of the documents it sampled. Every read of the table binds the org, the
namespace and the task, selects named columns and reads `FINAL` without merging across
partitions: every row of a task carries its `expires_at`, so a task lies in one part. A
row is inserted without `ts` and `version`, which the column defaults stamp.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from server.core import ch
from server.core.repo_base import query_all_sliced
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.decision_strata import ORIGIN_KEYS
from server.knowledge.store.documents import list_filters_sql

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
# The live documents of the namespaces and sources, each with its source and origin keys,
# in the draw's hash order; `LIMIT BY` gives each value tuple of the origin keys its own
# first rows, so a small origin is never crowded out by a large one.
_CANDIDATES: Final = f"""
SELECT namespace, source_uri, {_SOURCE_NAME} AS source_name, {_ORIGIN_VALUES},
       cityHash64({{seed:UInt64}}, namespace, source_uri) AS h
FROM loom.documents FINAL
WHERE org = {{org:String}} AND namespace IN {{namespaces:Array(String)}}
  AND {_SOURCE_NAME} IN {{sources:Array(String)}}/*where*/
ORDER BY h, namespace, source_uri
LIMIT {{per:UInt32}} BY {", ".join(ORIGIN_KEYS)}"""
# The other ends of the live links one of the namespace's own items asserts at each key,
# items only (an entity end names no document), each pair once, in the draw's hash order.
_LINKED: Final = """
SELECT end_key, other_address
FROM loom.item_link_ends FINAL
WHERE org = {org:String} AND end_key IN {keys:Array(UInt64)} AND namespace = {ns:String}
  AND removed = 0 AND NOT startsWith(other_address, 'entity:')
GROUP BY end_key, other_address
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
    """The namespace's task row of `task_id`; None for a task of another namespace or none."""
    with ch.own_write_reads():
        rows = await ch.get_client().query_all(
            _TASK, {"org": org, "ns": namespace, "task": task_id}, settings=dict(FINAL_SETTINGS)
        )
    return rows[0] if rows else None


async def items_page(
    org: str, namespace: str, task_id: str, *, after: str, limit: int
) -> list[dict[str, Any]]:
    """At most `limit` item rows of the task past item id `after`, in item id order."""
    return await ch.get_client().query_all(
        _ITEMS,
        {"org": org, "ns": namespace, "task": task_id, "after": after, "lim": limit},
        settings=dict(FINAL_SETTINGS),
    )


async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
    """Per origin and storing namespace: `precision_drawn`, `documents_drawn`,
    `linked_drawn`, and `uris`, the address of every item."""
    return await ch.get_client().query_all(
        _PROGRESS, {"org": org, "ns": namespace, "task": task_id}, settings=dict(FINAL_SETTINGS)
    )


async def document_candidates(
    org: str,
    namespaces: Sequence[str],
    sources: Sequence[str],
    *,
    seed: int,
    per: int,
    dated: DateRange | None = None,
    uris: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """The live documents of `namespaces` written by one of `sources`, as `knowledge.list`
    scans them under either authority, each with its `source_name`, its `ORIGIN_KEYS`
    values and `h`, its place in the hash order of `seed`: in that order, at most `per`
    for each value tuple of the origin keys. With `dated`, those dated within it; with
    `uris`, those at one of the addresses."""
    if not namespaces or not sources:
        return []
    params: dict[str, Any] = {
        "org": org,
        "namespaces": list(namespaces),
        "sources": list(sources),
        "seed": seed,
        "per": per,
    }
    where = list_filters_sql(
        params, include_superseded=False, tag_filter=None, tags_none=(), dated=dated
    )
    if not uris:
        return await ch.get_client().query_all(_CANDIDATES.replace("/*where*/", where), params)
    where += " AND source_uri IN {uris:Array(String)}"
    return await query_all_sliced(
        ch.get_client(),
        _CANDIDATES.replace("/*where*/", where),
        params | {"uris": list(uris)},
        "uris",
    )


async def linked_addresses(
    org: str, namespace: str, keys: Sequence[int], *, seed: int, per: int
) -> list[dict[str, Any]]:
    """For each address key of `keys`, the items at the other end of the live links an
    item of `namespace` asserts there, in either direction: rows of `end_key` and
    `other_address`, at most `per` a key, in the hash order of `seed`."""
    if not keys:
        return []
    return await query_all_sliced(
        ch.get_client(),
        _LINKED,
        {"org": org, "ns": namespace, "keys": list(keys), "seed": seed, "per": per},
        "keys",
    )
