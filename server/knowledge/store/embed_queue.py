"""The statements of a content shard's embedding drain
(docs/architecture/content-shards.md#the-embedding-drain): its reads of the queued chunks,
its read of a batch's segments with their versions' heads, the delete of the queue rows it
settled and its count of those queued beside a row under another model, its `metering` rows
and its read of an org's spend; and the read of an org's backlog that pauses the sync of its
sources in content namespaces (docs/architecture/content-shards.md#backpressure). Each
statement runs on the shard's writer client (`ch.ContentShardClient`), which sends it as a
decision under sequential consistency, and starts with its marker. ClickHouse-only and Lite
have no content shard.

`embed_queue`'s key is `(org_id, ins_time, ns_id, doc_key, content_version, chunk, model)`,
so each read is a range of the key: the next org with queued chunks is the first row past
the one before, and an org's chunks newest first, from where its last read stopped, are the
key read backwards. A read costs the rows it returns, however long the queue is. A row at
queued time zero is parked (`park`): no read of the drain reaches it."""

from __future__ import annotations

import base64
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import ch, ch_params
from server.knowledge.domain.content_backpressure import BacklogModels

# A queued chunk's key, and a version's: (org_id, ns_id, doc_key, content_version, chunk).
ChunkKey = tuple[int, int, bytes, int, int]
VersionKey = tuple[int, int, bytes, int]
# Where an org's next read starts, below a queue row: (queued at in milliseconds since the
# epoch, ns_id, doc_key, content_version, chunk, model), the key's order after the org.
Cursor = tuple[int, int, bytes, int, int, str]
# A queue row's key after its namespace: (queued at in milliseconds since the epoch,
# doc_key, content_version, chunk, model).
QueueRow = tuple[int, bytes, int, int, str]

# The first org with a queued chunk after `after`, and its name.
_NEXT_ORG = """
/* content:embed_queue_orgs */
SELECT org_id, org FROM embed_queue
WHERE org_id > {after:UInt64} AND ins_time > toDateTime64(0, 3)
ORDER BY org_id
LIMIT 1
"""

# An org's queue rows newest first, the models of `skip_models` left out, from below where
# its last read stopped (`_BELOW`) or from its newest, down to above a row (`_ABOVE`) or to
# its oldest.
_QUEUED = """
/* content:embed_queue_read */
SELECT ns_id, doc_key, content_version, chunk, model,
       toUnixTimestamp64Milli(ins_time) AS at, org, namespace
FROM embed_queue
WHERE org_id = {{org_id:UInt64}} AND ins_time > toDateTime64(0, 3)
  AND model NOT IN {{skip_models:Array(String)}}{below}{above}
ORDER BY ins_time DESC, ns_id DESC, doc_key DESC, content_version DESC, chunk DESC, model DESC
LIMIT {{rows:UInt64}}
"""
_ROW_KEY = "(toUnixTimestamp64Milli(ins_time), ns_id, doc_key, content_version, chunk, model)"
_BELOW = (
    " AND ins_time <= fromUnixTimestamp64Milli({at:Int64})"
    f" AND {_ROW_KEY} < ({{at:Int64}}, {{ns_id:UInt64}}, {{doc_key:FixedString(16)}},"
    " {content_version:UInt64}, {chunk:UInt32}, {model:String})"
)
_ABOVE = (
    " AND ins_time >= fromUnixTimestamp64Milli({over_at:Int64})"
    f" AND {_ROW_KEY} > ({{over_at:Int64}}, {{over_ns_id:UInt64}},"
    " {over_doc_key:FixedString(16)}, {over_content_version:UInt64}, {over_chunk:UInt32},"
    " {over_model:String})"
)
_CURSOR = ("at", "ns_id", "doc_key", "content_version", "chunk", "model")


def _segments_sql(heads_in: str, segments_in: str) -> str:
    """The newest head of each version asked, its state and, for a live one, its source, key
    number and wrapped key, beside the segments asked of it, each with its sealed text while
    the head is `live`: a row with no segment (`chunk_count` 0) where the shard holds none
    of them. A version whose head is no longer `live` answers no text, so nothing of it is
    opened. Both tables are read by their keys (`heads_in`, `segments_in`, terms over bound
    parameters). A segment stored twice, by a retried insert or a replay, holds the same
    bytes and is read once."""
    return f"""
/* content:embed_drain_versions */
SELECT h.org_id AS org_id, h.ns_id AS ns_id, h.doc_key AS doc_key,
       h.content_version AS content_version, h.state AS state, h.source_id AS source_id,
       h.key_no AS key_no, if(h.state = 'live', hex(h.wrapped_key), '') AS wrapped_key,
       s.chunk AS chunk, s.chunk_count AS chunk_count, s.window_start AS window_start,
       s.window_end AS window_end, if(h.state = 'live', base64Encode(s.enc), '') AS enc,
       s.hidden AS hidden, s.hidden_reason AS hidden_reason, s.hidden_passage AS hidden_passage
FROM (
    SELECT org_id, ns_id, doc_key, content_version,
           toString(argMax(state, head_version)) AS state,
           argMax(source_id, head_version) AS source_id,
           argMax(key_no, head_version) AS key_no,
           argMax(wrapped_key, head_version) AS wrapped_key
    FROM heads
    WHERE {heads_in}
    GROUP BY org_id, ns_id, doc_key, content_version
) AS h
LEFT JOIN (
    SELECT org_id, ns_id, doc_key, content_version, chunk, chunk_count, window_start,
           window_end, enc, hidden, hidden_reason, hidden_passage
    FROM segments
    WHERE {segments_in}
    LIMIT 1 BY content_version, org_id, ns_id, doc_key, chunk
) AS s ON h.org_id = s.org_id AND h.ns_id = s.ns_id AND h.doc_key = s.doc_key
      AND h.content_version = s.content_version
"""


_VERSION = "Tuple(UInt64, UInt64, FixedString(16), UInt64)"
_SEGMENT = "Tuple(UInt64, UInt64, UInt64, FixedString(16), UInt32)"

# A namespace's queue rows a batch settled, by their key after the org; the queued times
# bound the key's range the delete reads.
_SETTLE = (
    "/* content:embed_queue_settle */ DELETE FROM embed_queue "
    "WHERE org_id = {{org_id:UInt64}} AND ins_time >= fromUnixTimestamp64Milli({{lo:Int64}}) "
    "AND ins_time <= fromUnixTimestamp64Milli({{hi:Int64}}) AND ns_id = {{ns_id:UInt64}} "
    "AND ({where})"
)
_ROW = "(toUnixTimestamp64Milli(ins_time), doc_key, content_version, chunk, model)"
_ROW_TYPE = "Tuple(Int64, FixedString(16), UInt64, UInt32, String)"
# The same rows again at queued time zero, before `_SETTLE` deletes them: parked, below
# every read of the drain, and counted by a switch's exact read as done under their model.
_PARK = (
    "/* content:embed_queue_park */ INSERT INTO embed_queue (org_id, ns_id, doc_key, "
    "content_version, chunk, model, org, namespace, agent, user_id, session_id, ins_time) "
    "SELECT org_id, ns_id, doc_key, content_version, chunk, model, org, namespace, agent, "
    "user_id, session_id, toDateTime64(0, 3) FROM embed_queue "
    "WHERE org_id = {{org_id:UInt64}} AND ins_time >= fromUnixTimestamp64Milli({{lo:Int64}}) "
    "AND ins_time <= fromUnixTimestamp64Milli({{hi:Int64}}) AND ns_id = {{ns_id:UInt64}} "
    "AND ({where})"
)

# The tokens the drain sent for the org's namespaces on the shard since `since`.
_SPENT = """
/* content:embed_tokens_spent */
SELECT sum(value) AS n FROM metering
WHERE org_id = {org_id:UInt64} AND ns_id IN {ns_ids:Array(UInt64)}
  AND hour >= {since:DateTime('UTC')} AND startsWith(metric, {prefix:String})
"""
_TOKENS_PREFIX = "embedding_tokens:"
# The queue rows a batch settled per namespace that were its org's backlog
# (`content_backpressure.backlog_models`): landed, dropped or ended, metered by the minute:
# at most a row a namespace for each minute the drain settled any such row in. An org's rows
# settled since its backlog began are its share of the drain over that time. A switch's
# backfill, queued under the new model alone, is not metered, as it is no backlog of the
# org's (`backlog`). Kept a day (`016_settled_metering_ttl.sql`): a backlog read sums the
# last hour.
SETTLED_METRIC = "embed_queue_settled"

# How many of a namespace's queue rows, by their key after the namespace less the model,
# have a row under `beside` at their queued time (`count_beside`).
_COUNT_BESIDE = (
    "/* content:embed_queue_beside */ SELECT uniqExact(ins_time, doc_key, content_version, "
    "chunk) AS n FROM embed_queue WHERE org_id = {{org_id:UInt64}} "
    "AND ins_time >= fromUnixTimestamp64Milli({{lo:Int64}}) "
    "AND ins_time <= fromUnixTimestamp64Milli({{hi:Int64}}) AND ns_id = {{ns_id:UInt64}} "
    "AND model = {{beside:String}} AND ({where})"
)
_SPOT = "(toUnixTimestamp64Milli(ins_time), doc_key, content_version, chunk)"
_SPOT_TYPE = "Tuple(Int64, FixedString(16), UInt64, UInt32)"

# An org's backlog rows on the shard, parked rows left out, with when its oldest was queued,
# and the rows the drain settled for their namespaces there in the minutes that began since
# then, from `since` at the earliest (`backlog`). The rows are a namespace's rows under one
# model (`_UNDER_MODEL`) and a namespace's chunks queued under both of two models at one
# time (`_UNDER_BOTH`). Both tables are read by their key's first columns; a row of
# `_UNDER_MODEL` inserted twice and not merged yet counts twice, which errs towards a pause.
_BACKLOG = """
/* content:embed_backlog */
WITH (
    SELECT (count(), min(t)) FROM ({rows})
) AS q
SELECT q.1 AS queued, q.2 AS oldest, sumIf(value, hour >= q.2) AS settled
FROM metering
WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns_ids:Array(UInt64)}}
  AND hour >= {{since:DateTime('UTC')}} AND metric = {{metric:String}}
"""
_UNDER_MODEL = """
    SELECT ins_time AS t FROM embed_queue
    WHERE org_id = {org_id:UInt64} AND ins_time > toDateTime64(0, 3)
      AND (ns_id, model) IN {served:Array(Tuple(UInt64, String))}
"""
# Grouped in the key's order (`_IN_ORDER`), so the read holds one group at a time. A chunk
# queued under both at one time is the writer's: a switch away from a serving model this
# process cannot embed queues its chunks at its own time (`content_vectors.requeue`).
_UNDER_BOTH = """
    SELECT ins_time AS t FROM embed_queue
    WHERE org_id = {org_id:UInt64} AND ins_time > toDateTime64(0, 3)
      AND (ns_id, model) IN {pairs:Array(Tuple(UInt64, String))}
    GROUP BY org_id, ins_time, ns_id, doc_key, content_version, chunk
    HAVING uniqExact(model) = 2
"""
_IN_ORDER: Final = {"optimize_aggregation_in_order": 1}


def tokens_metric(model: str) -> str:
    """The `metering` measure of the tokens the drain sent to the embedder under `model`."""
    return f"{_TOKENS_PREFIX}{model}"


@dataclass(frozen=True)
class Queued:
    """A queued chunk as a read found it: its key, its org's and namespace's names, and its
    queue rows, each when it was queued (milliseconds since the epoch) and its model, in the
    read's order."""

    key: ChunkKey
    org: str
    namespace: str
    rows: tuple[tuple[int, str], ...]

    @property
    def org_id(self) -> int:
        return self.key[0]

    @property
    def version(self) -> VersionKey:
        return self.key[:4]

    @property
    def models(self) -> tuple[str, ...]:
        return tuple(sorted({m for _, m in self.rows}))

    @property
    def cursor(self) -> Cursor:
        """Where a read below this chunk starts: its last row."""
        at, model = self.rows[-1]
        return (at, *self.key[1:], model)

    @property
    def newest(self) -> Cursor:
        """Where a read above this chunk stops: its first row."""
        at, model = self.rows[0]
        return (at, *self.key[1:], model)


async def next_org(client: ch.ContentShardClient, after: int) -> tuple[int, str] | None:
    """The shard's first org after `after` with a queued chunk, and its name; None when
    there is none."""
    rows = await client.query_all(_NEXT_ORG, {"after": after})
    return (int(rows[0]["org_id"]), str(rows[0]["org"])) if rows else None


async def queued(
    client: ch.ContentShardClient,
    org_id: int,
    *,
    below: Cursor | None,
    above: Cursor | None = None,
    skip_models: Collection[str],
    rows: int,
) -> tuple[list[Queued], bool]:
    """The org's queued chunks on the shard newest first, below `below` or from its newest,
    down to above `above` or to its oldest, the models of `skip_models` left out, from at
    most `rows` queue rows (`_QUEUED`); and whether they are every row in that range. A
    chunk's rows queued at one time are one `Queued`; where the read stops between them, the
    next read below it finds the rest."""
    params: dict[str, Any] = {"org_id": org_id, "skip_models": sorted(skip_models), "rows": rows}
    if below is not None:
        params |= dict(zip(_CURSOR, below, strict=True))
    if above is not None:
        params |= {f"over_{name}": v for name, v in zip(_CURSOR, above, strict=True)}
    sql = _QUEUED.format(
        below="" if below is None else _BELOW, above="" if above is None else _ABOVE
    )
    found = await client.query_all(sql, params)
    out: list[Queued] = []
    for r in found:
        doc_key, content_version = bytes(r["doc_key"]), int(r["content_version"])
        key: ChunkKey = (org_id, int(r["ns_id"]), doc_key, content_version, int(r["chunk"]))
        row = (int(r["at"]), str(r["model"]))
        if out and out[-1].key == key and out[-1].rows[-1][0] == row[0]:
            last = out.pop()
            out.append(Queued(key, last.org, last.namespace, (*last.rows, row)))
        else:
            out.append(Queued(key, str(r["org"]), str(r["namespace"]), (row,)))
    return out, len(found) < rows


async def segments(
    client: ch.ContentShardClient, chunks: Mapping[VersionKey, Collection[int]]
) -> dict[VersionKey, list[dict[str, Any]]]:
    """Each asked version's newest head with the segment rows asked of it, in chunk order,
    `enc` as bytes; one row with `chunk_count` 0 where the shard holds none of them
    (`_segments_sql`): one statement. A version the shard holds no head of is left out."""
    versions = sorted(chunks)
    heads_in, heads_params = ch_params.one_of(
        "(org_id, ns_id, doc_key, content_version)", versions, "v", of=_VERSION
    )
    segments_in, segments_params = ch_params.one_of(
        "(content_version, org_id, ns_id, doc_key, chunk)",
        [
            (cv, org_id, ns_id, doc_key, c)
            for (org_id, ns_id, doc_key, cv) in versions
            for c in sorted(chunks[org_id, ns_id, doc_key, cv])
        ],
        "s",
        of=_SEGMENT,
    )
    rows = await client.query_all(
        _segments_sql(heads_in, segments_in), {**heads_params, **segments_params}
    )
    out: dict[VersionKey, list[dict[str, Any]]] = {}
    for r in rows:
        key = (int(r["org_id"]), int(r["ns_id"]), bytes(r["doc_key"]), int(r["content_version"]))
        out.setdefault(key, []).append({**r, "enc": base64.b64decode(r["enc"])})
    for found in out.values():
        found.sort(key=lambda r: int(r["chunk"]))
    return out


async def settle(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    rows: Sequence[QueueRow],
) -> None:
    """Delete the namespace's queue rows `rows`, each (queued at, doc_key, content_version,
    chunk, model): the rows a batch settled, whose vector landed or was dropped, or that it
    will never send."""
    await _each_row(client, _SETTLE, org_id, ns_id, rows)


async def park(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    rows: Sequence[QueueRow],
) -> None:
    """Park the namespace's queue rows `rows`, each (queued at, doc_key, content_version,
    chunk, model): insert each again at queued time zero (`_PARK`), then delete it. A
    retry after a cut copy inserts the same rows, which the table's key merges."""
    await _each_row(client, _PARK, org_id, ns_id, rows, dedup=False)
    await settle(client, org_id, ns_id, rows)


async def _each_row(
    client: ch.ContentShardClient,
    statement: str,
    org_id: int,
    ns_id: int,
    rows: Sequence[QueueRow],
    *,
    dedup: bool = True,
) -> None:
    """Run `statement` on the namespace's queue rows `rows`, as many statements as their
    keys take, each bounded by the rows' queued times."""
    if not rows:
        return
    bounds = {
        "org_id": org_id,
        "ns_id": ns_id,
        "lo": min(r[0] for r in rows),
        "hi": max(r[0] for r in rows),
    }
    for where, params in ch_params.one_of_by_statement(_ROW, sorted(set(rows)), "k", of=_ROW_TYPE):
        await client.execute(statement.format(where=where), {**bounds, **params}, dedup=dedup)


async def meter(client: ch.ContentShardClient, rows: Sequence[dict[str, Any]]) -> None:
    """Insert `metering` rows on the shard (`content_metering`)."""
    if rows:
        await client.insert("metering", list(rows))


async def count_beside(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    rows: Sequence[QueueRow],
    model: str,
) -> int:
    """How many of the namespace's queue rows `rows`, each (queued at, doc_key,
    content_version, chunk, model), have a row under `model` at their queued time
    (`_COUNT_BESIDE`)."""
    spots = sorted({r[:4] for r in rows})
    if not spots:
        return 0
    where, params = ch_params.one_of(_SPOT, spots, "k", of=_SPOT_TYPE)
    bounds = {
        "org_id": org_id,
        "ns_id": ns_id,
        "lo": spots[0][0],
        "hi": spots[-1][0],
        "beside": model,
    }
    found = await client.query_all(_COUNT_BESIDE.format(where=where), {**bounds, **params})
    return int(found[0]["n"]) if found else 0


async def spent(
    client: ch.ContentShardClient, org_id: int, ns_ids: Collection[int], since: datetime
) -> int:
    """The tokens the drain sent for the org's namespaces `ns_ids` on the shard in the hours
    from `since`."""
    params = {
        "org_id": org_id,
        "ns_ids": sorted(ns_ids),
        "since": since.replace(tzinfo=None),
        "prefix": _TOKENS_PREFIX,
    }
    rows = await client.query_all(_SPENT, params)
    return int(rows[0]["n"] or 0) if rows else 0


@dataclass(frozen=True)
class Backlog:
    """An org's backlog rows on a shard and when the oldest of them was queued (naive UTC,
    None with none queued), and the rows the drain settled for it there in the minutes that
    began since then, from a given minute at the earliest."""

    queued: int
    settled: int
    oldest: datetime | None = None


async def backlog(
    client: ch.ContentShardClient,
    org_id: int,
    counted: Mapping[int, BacklogModels],
    since: datetime,
) -> Backlog:
    """The org's `Backlog` on the shard, of the rows of each namespace of `counted` under
    its `BacklogModels`, and its settled rows from the minute `since` at the earliest
    (`_BACKLOG`); none, with no statement, for no namespace."""
    if not counted:
        return Backlog(0, 0)
    served = sorted((ns_id, m.model) for ns_id, m in counted.items() if m.beside is None)
    pairs = sorted(
        (ns_id, model)
        for ns_id, m in counted.items()
        if m.beside is not None
        for model in (m.model, m.beside)
    )
    params: dict[str, Any] = {
        "org_id": org_id,
        "served": served,
        "pairs": pairs,
        "ns_ids": sorted(counted),
        "since": since.replace(tzinfo=None),
        "metric": SETTLED_METRIC,
    }
    parts = [sql for sql, wanted in ((_UNDER_MODEL, served), (_UNDER_BOTH, pairs)) if wanted]
    sql = _BACKLOG.format(rows="UNION ALL".join(parts))
    rows = await client.query_all(sql, params, settings=_IN_ORDER)
    row = rows[0] if rows else {}
    queued = int(row.get("queued") or 0)
    oldest = row.get("oldest") if queued else None
    return Backlog(
        queued,
        int(row.get("settled") or 0),
        oldest.replace(tzinfo=None) if isinstance(oldest, datetime) else None,
    )
