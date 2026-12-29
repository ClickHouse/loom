"""A source's sync state once its namespace's documents live on content shards, under the
Postgres authority (docs/architecture/content-shards.md#sync-state), with `pg_cursors`'
signatures. The head of each (org, consumer, namespace, scope) stays a row of
`loom.cursors`; each entry of a map the head keeps by document is a row of the namespace's
`sync_entries`, keyed `(org_id, ns_id, source_id, consumer, scope, map, entry)`.

A writer's batch inserts a turn's entries after its heads (its step 7, `content_writer`),
built by `entry_rows`, and the turn's `put` writes the head alone once the batch answered:
a cursor never passes an entry that did not land. A turn cut after the insert and before
its `put` fetches those changes again, and one cut before the insert leaves the cursor
where it was. An entry a head no longer holds is a row with an empty member: the table
keeps each key's newest row by `ins_time`, and every read passes over an empty one. A batch
inserts on its writer bucket's shard, so a read takes each key's newest row over every
shard of the namespace. `copy_page` copies a page of heads, their members onto the shards
and the heads with the copy's record in one Postgres transaction. ClickHouse-only and Loom
Lite never call this module.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final
from uuid import UUID

from server.core import content_directory, pg
from server.core.content_directory import Entry
from server.core.pg_cursors import (
    PUT_HEAD,
    Head,
    Member,
    Row,
    copy_heads,
    copy_position,
    details,
    get_many,
    require_done,
    set_record,
)
from server.knowledge.store import shard_reads, shard_writes
from server.knowledge.store.shard_reads import ShardRows

SYNC_ENTRIES: Final = "/* content:sync_entries */"

# The entries asked for, each key's newest row on the shard with its time, an empty member
# among them: the caller keeps the newest over the namespace's shards.
_ENTRIES = (
    "SELECT 1 AS found, ns_id, scope, map, entry, argMax(member, ins_time) AS member, "
    "max(ins_time) AS at FROM sync_entries "
    "WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}} "
    "AND consumer = {{consumer:String}} AND {where} GROUP BY ns_id, scope, map, entry"
)
_OF_HEAD = "(source_id, scope) = ({source_id:UUID}, {scope:String})"
_NAMED = "(source_id, scope, map, entry) IN {keys:Array(Tuple(UUID, String, String, String))}"

# Each head's source id, by its key.
_SOURCES = """
SELECT k.org, k.namespace, k.scope, c.source_id
FROM unnest($2::text[], $3::text[], $4::text[]) AS k(org, namespace, scope)
JOIN loom.cursors c ON c.org = k.org AND c.consumer = $1 AND c.namespace = k.namespace
    AND c.scope = k.scope
"""


def source_uuid(source_id: str | UUID) -> UUID:
    """A head's source id as `sync_entries` keys it. ValueError for one that is not a UUID,
    which keys no entry."""
    return source_id if isinstance(source_id, UUID) else UUID(source_id)


def entry_rows(
    source_id: str | UUID,
    consumer: str,
    scope: str,
    members: Mapping[str, Mapping[str, str]],
    gone: Mapping[str, Iterable[str]] | None = None,
) -> tuple[dict[str, Any], ...]:
    """The `sync_entries` rows of a head's members, map -> entry -> member text, and of the
    entries `gone` names (map -> entries) that it no longer holds, each an empty member:
    what a batch's entry carries (`content_batch.Entry.sync`), less the namespace's ids and
    names, which the writer adds. ValueError for an empty member, which reads as gone."""
    source = source_uuid(source_id)
    rows: list[dict[str, Any]] = []
    for name, held in members.items():
        for entry, text in held.items():
            if not text:
                raise ValueError("a held member has text: an empty one reads as gone")
            rows.append(_row(source, consumer, scope, name, entry, text))
    for name, entries in (gone or {}).items():
        rows += [_row(source, consumer, scope, name, e, "") for e in entries]
    return tuple(rows)


def _row(
    source: UUID, consumer: str, scope: str, name: str, entry: str, text: str
) -> dict[str, Any]:
    return {
        "source_id": source,
        "consumer": consumer,
        "scope": scope,
        "map": name,
        "entry": entry,
        "member": text,
    }


async def put(org: str, consumer: str, namespace: str, scope: str, row: Row) -> None:
    """Write the head alone, once the batch that inserted its turn's entries answered.
    ValueError for a row with members, which go in that batch (`entry_rows`)."""
    if row.members:
        raise ValueError("a head's members go in its batch's sync entries, not with the head")
    await pg.execute(
        PUT_HEAD,
        org,
        consumer,
        namespace,
        scope,
        row.source_id,
        row.value,
        row.detail,
        row.status,
        row.last_synced_at,
        row.verified_gap_s,
    )


async def members(consumer: str, org: str, namespace: str, scope: str) -> list[tuple[str, str]]:
    """Every member of a head, `(map, member text)`, in key order: one read of the head's
    source id from Postgres, then one statement a shard of the namespace by the key's
    prefix. A head that does not exist has none."""
    sources = await _sources(consumer, [(org, namespace, scope)])
    source = sources.get((org, namespace, scope))
    if source is None:
        return []
    params = {"source_id": str(source), "scope": scope}
    found = await _read(org, namespace, consumer, _OF_HEAD, params)
    return [(m, text) for (_, m, _), text in sorted(found.items())]


async def entries(consumer: str, wanted: Sequence[tuple[str, str, str, str, str]]) -> list[Member]:
    """The named members, each `(org, namespace, scope, map, entry)`, by key, in key order;
    one that is not stored is left out. One read of the heads' source ids, then one
    statement a shard of each namespace."""
    if not wanted:
        return []
    sources = await _sources(consumer, sorted({(o, n, s) for o, n, s, _, _ in wanted}))
    by_namespace: dict[tuple[str, str], list[tuple[str, str, str, str]]] = defaultdict(list)
    for org, namespace, scope, name, entry in wanted:
        source = sources.get((org, namespace, scope))
        if source is not None:
            by_namespace[(org, namespace)].append((str(source), scope, name, entry))
    out: list[Member] = []
    for (org, namespace), keys in sorted(by_namespace.items()):
        found = await _read(org, namespace, consumer, _NAMED, {"keys": sorted(set(keys))})
        out += [Member(org, namespace, s, m, text) for (s, m, _), text in sorted(found.items())]
    return out


async def _sources(
    consumer: str, keys: Sequence[tuple[str, str, str]]
) -> dict[tuple[str, str, str], UUID]:
    """The source id of each head of `keys` that has one a UUID: a key Postgres cannot
    store holds no head."""
    stored = [k for k in keys if not pg.unstorable(k)]
    if not stored:
        return {}
    rows = await pg.fetch(_SOURCES, consumer, *(list(c) for c in zip(*stored, strict=True)))
    out = {}
    for r in rows:
        try:
            out[(r["org"], r["namespace"], r["scope"])] = source_uuid(str(r["source_id"]))
        except ValueError:
            continue  # a head written with no source keys no entry
    return out


async def _read(
    org: str, namespace: str, consumer: str, where: str, params: Mapping[str, Any]
) -> dict[tuple[str, str, str], str]:
    """The namespace's entries `where` names, each key's newest row over its shards, the
    empty ones left out: (scope, map, entry) -> member text. A namespace being restored or
    dropped refuses, as its writer does; a name never created has none."""
    sql = _ENTRIES.format(where=where)

    async def statement(shard: int, found: Sequence[Entry]) -> ShardRows:
        [entry] = found
        client = await content_directory.search_client(shard)
        sent = {"org_id": entry.org_id, "ns": [entry.ns_id], "consumer": consumer, **params}
        return await shard_reads.run(
            client, f"{SYNC_ENTRIES} {shard_reads.placed(sql)}", sent, shard_reads.keyed()
        )

    resolution = await content_directory.resolve(org, [namespace])
    read = await shard_reads.read_shards(org, resolution, statement)
    read.refuse_left_out()
    newest: dict[tuple[str, str, str], tuple[Any, str]] = {}
    for r in read.all_rows():
        key = (str(r["scope"]), str(r["map"]), str(r["entry"]))
        if key not in newest or r["at"] > newest[key][0]:
            newest[key] = (r["at"], str(r["member"]))
    return {k: text for k, (_, text) in newest.items() if text}


async def copy_page(
    conn: Any,
    consumer: str,
    heads: Sequence[tuple[tuple[str, str, str], Row]],
    *,
    record: str,
    position: str,
) -> tuple[int, int]:
    """One page of a copy in one transaction on `conn`: the heads Postgres does not hold
    yet, keyed `(org, namespace, scope)`, their members inserted on their namespaces'
    shards before the transaction commits, and the record moved to `position`. A head
    Postgres holds is kept with its members. A page run again after a failed commit inserts
    the same rows, which the table keeps once. The heads and members inserted."""
    async with conn.transaction():
        new = await copy_heads(conn, consumer, [(k, replace(r, members={})) for k, r in heads])
        copied = await _insert_members(consumer, [(k, r) for k, r in heads if k in new])
        await set_record(conn, record, position)
    return len(new), copied


async def _insert_members(consumer: str, heads: Sequence[tuple[tuple[str, str, str], Row]]) -> int:
    """The members of `heads` as `sync_entries` rows on the shard of each namespace's
    lowest writer bucket, read from the directory in Postgres; the rows inserted."""
    by_namespace: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for (org, namespace, scope), row in heads:
        by_namespace[(org, namespace)] += entry_rows(row.source_id, consumer, scope, row.members)
    inserted = 0
    for (org, namespace), rows in sorted(by_namespace.items()):
        if not rows:
            continue
        entry = await content_directory.read_for_write(org, namespace)
        ids = {"org_id": entry.org_id, "ns_id": entry.ns_id, "org": org, "namespace": namespace}
        client = await content_directory.writer_client(entry.shard_of_bucket(0))
        await shard_writes.insert(client, "sync_entries", [{**ids, **r} for r in rows])
        inserted += len(rows)
    return inserted


__all__ = [
    "SYNC_ENTRIES",
    "Head",
    "Member",
    "Row",
    "copy_page",
    "copy_position",
    "details",
    "entries",
    "entry_rows",
    "get_many",
    "members",
    "put",
    "require_done",
    "source_uuid",
]
