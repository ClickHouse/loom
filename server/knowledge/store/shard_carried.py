"""A content namespace's per-document rows on one of its shards, for a shard write that writes
rows again or deletes them (docs/architecture/content-writers.md#shard-writes). Each statement
goes through the shard's writer service, under sequential consistency
(`ch.ContentShardClient`), so it reads every row an acknowledged batch inserted. A read hands
back a sealed column sealed (`content_batch.unseal_carried` opens it) and `doc_key` as bytes.
Under the Postgres authority alone: ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from server.core import ch, ch_params
from server.knowledge.domain.content_batch import PER_DOCUMENT

# The per-document tables a plain MergeTree keeps, which take no FINAL.
_UNREPLACED: Final = frozenset({"dataset_rows", "document_mark_events"})
_IN_NAMESPACE: Final = "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
# Every column, `doc_key` as hex, which every client hands back alike (`shard_writes`).
_COLUMNS: Final = "* EXCEPT (doc_key), hex(doc_key) AS doc_key_hex"
# A page of the records a source wrote in the states asked for, in key order past `after`,
# so the read stops near its LIMIT.
_RECORDS: Final = (
    f"/* content:carried_source_records */ SELECT {_COLUMNS} FROM item_derivations FINAL "
    f"{_IN_NAMESPACE} AND doc_key > unhex({{after:String}}) AND source_name = {{src:String}} "
    "AND state IN {states:Array(String)} ORDER BY doc_key LIMIT {n:UInt32}"
)
_NEWEST_HELD: Final = (
    "/* content:carried_newest_held */ SELECT max(version) AS v FROM knowledge_held_items "
    f"{_IN_NAMESPACE}"
)
_TURN_MAPS: Final = (
    f"/* content:carried_turn_maps */ SELECT {_COLUMNS} FROM discussion_turns FINAL "
    f"{_IN_NAMESPACE} AND (doc_key, revision) IN {{keys:Array(Tuple(FixedString(16), UInt64))}}"
)
# A page of one snapshot's rows, in key order past (`after_v`, `after_row`).
_SNAPSHOT_ROWS: Final = (
    f"/* content:carried_snapshot_rows */ SELECT {_COLUMNS} FROM dataset_rows {_IN_NAMESPACE} "
    "AND doc_key = {doc_key:FixedString(16)} AND dataset_id = {ds:String} "
    "AND snapshot_id = {snap:UInt64} "
    "AND (content_version, row_id) > ({after_v:UInt64}, {after_row:UInt32}) "
    "ORDER BY content_version, row_id LIMIT {n:UInt32}"
)
_DROP_SUPERSEDED: Final = (
    f"/* content:held_superseded_drop */ DELETE FROM knowledge_held_items {_IN_NAMESPACE} "
    "AND doc_key = {doc_key:FixedString(16)} AND match_hmac = {key:String} "
    "AND version < {v:UInt64}"
)
_DROP_ABSENT: Final = (
    f"/* content:held_absent_drop */ DELETE FROM knowledge_held_items {_IN_NAMESPACE} "
    "AND doc_key IN {doc_keys:Array(FixedString(16))} AND state = 'held' "
    "AND (doc_key, placeholder_ref) NOT IN {kept:Array(Tuple(FixedString(16), String))}"
)
_DROP_SNAPSHOT: Final = (
    f"/* content:snapshot_drop */ DELETE FROM dataset_rows {_IN_NAMESPACE} "
    "AND doc_key = {doc_key:FixedString(16)} AND dataset_id = {ds:String} "
    "AND snapshot_id = {snap:UInt64}"
)
# A replaced snapshot's rows serve no read: its delete is not waited for, as on main.
_NO_WAIT: Final = {"lightweight_deletes_sync": 0}


def _stored(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        row = dict(r)
        row["doc_key"] = bytes.fromhex(str(row.pop("doc_key_hex")))
        out.append(row)
    return out


async def document_rows(
    c: ch.ContentShardClient, table: str, org_id: int, ns_id: int, doc_keys: Collection[bytes]
) -> list[dict[str, Any]]:
    """Every row the shard behind `c` holds of `table`, a per-document table
    (`content_batch.PER_DOCUMENT`), for the documents `doc_keys` of a namespace: its newest
    version of each key, or every row of a table that keeps no versions."""
    if table not in PER_DOCUMENT:
        raise ValueError(f"{table} is not a per-document table")
    final = "" if table in _UNREPLACED else " FINAL"
    sql = (
        f"/* content:carried_document_rows */ SELECT {_COLUMNS} FROM {table}{final} "
        f"{_IN_NAMESPACE} AND doc_key IN {{doc_keys:Array(FixedString(16))}}"
    )
    found: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(doc_keys))):
        found += await c.query_all(sql, {"org_id": org_id, "ns_id": ns_id, "doc_keys": part})
    return _stored(found)


async def turn_maps(
    c: ch.ContentShardClient, org_id: int, ns_id: int, keys: Collection[tuple[bytes, int]]
) -> list[dict[str, Any]]:
    """The newest version of each turn map at `keys`, each (doc_key, revision), on the
    shard behind `c`."""
    found: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(keys))):
        found += await c.query_all(_TURN_MAPS, {"org_id": org_id, "ns_id": ns_id, "keys": part})
    return _stored(found)


async def snapshot_rows(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    snapshot: tuple[str, int],
    *,
    after: tuple[int, int],
    limit: int,
) -> list[dict[str, Any]]:
    """Up to `limit` rows of the document's `snapshot` (dataset_id, snapshot_id) on the
    shard behind `c`, in (content_version, row_id) order past `after`: (0, 0) for the first
    page, since no version is 0."""
    params = {
        "org_id": org_id,
        "ns_id": ns_id,
        "doc_key": doc_key,
        "ds": snapshot[0],
        "snap": snapshot[1],
        "after_v": after[0],
        "after_row": after[1],
        "n": limit,
    }
    return _stored(await c.query_all(_SNAPSHOT_ROWS, params))


async def source_records(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    source_name: str,
    states: Sequence[str],
    *,
    after: bytes,
    limit: int,
) -> list[dict[str, Any]]:
    """Up to `limit` derivation records `source_name` wrote that read one of `states` on
    the shard behind `c`, past the document `after` (b"" for the first page), in document
    key order."""
    params = {
        "org_id": org_id,
        "ns_id": ns_id,
        "after": after.hex(),
        "src": source_name,
        "states": list(states),
        "n": limit,
    }
    return _stored(await c.query_all(_RECORDS, params))


async def newest_held_version(c: ch.ContentShardClient, org_id: int, ns_id: int) -> int:
    """The highest `version` of a namespace's held rows on the shard behind `c`, 0 for
    none."""
    row = await c.query_one(_NEWEST_HELD, {"org_id": org_id, "ns_id": ns_id})
    return int((row or {}).get("v") or 0)


async def drop_superseded(
    c: ch.ContentShardClient, org_id: int, ns_id: int, doc_key: bytes, match_hmac: str, v: int
) -> None:
    """Delete the versions of one held value's row older than `v` on the shard behind `c`."""
    await c.execute(
        _DROP_SUPERSEDED,
        {"org_id": org_id, "ns_id": ns_id, "doc_key": doc_key, "key": match_hmac, "v": v},
    )


async def drop_absent(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    kept: Mapping[bytes, Collection[str]],
) -> None:
    """Delete, on the shard behind `c`, the held rows of each document of `kept` (by
    doc_key, the placeholder references its text holds) whose reference it does not keep:
    one statement for each list of documents a parameter carries."""
    pairs = {k: [(k, ref) for ref in sorted(refs)] for k, refs in kept.items()}

    def widths(k: bytes) -> tuple[int, int]:  # the bytes a document adds to each parameter
        return ch_params.rendered_width(k), sum(map(ch_params.rendered_width, pairs[k]))

    for part in ch_params.chunks_multi(sorted(kept), widths=widths):
        await c.execute(
            _DROP_ABSENT,
            {
                "org_id": org_id,
                "ns_id": ns_id,
                "doc_keys": part,
                "kept": [p for k in part for p in pairs[k]],
            },
        )


async def drop_snapshot(
    c: ch.ContentShardClient, org_id: int, ns_id: int, doc_key: bytes, snapshot: tuple[str, int]
) -> None:
    """Delete the rows of the document's `snapshot` (dataset_id, snapshot_id) on the shard
    behind `c`, every version's."""
    await c.execute(
        _DROP_SNAPSHOT,
        {
            "org_id": org_id,
            "ns_id": ns_id,
            "doc_key": doc_key,
            "ds": snapshot[0],
            "snap": snapshot[1],
        },
        settings=_NO_WAIT,
    )


__all__ = [
    "document_rows",
    "drop_absent",
    "drop_snapshot",
    "drop_superseded",
    "newest_held_version",
    "snapshot_rows",
    "source_records",
    "turn_maps",
]
