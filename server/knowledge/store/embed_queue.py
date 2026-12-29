"""The statements of a content shard's embedding drain
(docs/architecture/content-shards.md#the-embedding-drain): its reads of the queued chunks,
its read of a batch's versions with their heads, the delete of the queue rows a batch
settled and its `metering` rows. Each statement runs on the shard's writer client
(`ch.ContentShardClient`), which sends it as a decision under sequential consistency, and
starts with its marker. ClickHouse-only and Lite have no content shard."""

from __future__ import annotations

import base64
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from server.core import ch, ch_params

# A queued chunk's key, and a queue row's: the chunk's and its model.
ChunkKey = tuple[int, int, bytes, int, int]
RowKey = tuple[int, int, bytes, int, int, str]
# A version's key: (org_id, ns_id, doc_key, content_version).
VersionKey = tuple[int, int, bytes, int]

# The orgs with queued chunks, in id order from the one after `after`, then from the first.
# Orgs and models the drain skips are left out. Only the key's first column and two
# low-cardinality columns are read.
_QUEUED_ORGS = """
/* content:embed_queue_orgs */
SELECT org_id FROM embed_queue
WHERE org NOT IN {skip_orgs:Array(String)} AND model NOT IN {skip_models:Array(String)}
GROUP BY org_id
ORDER BY org_id <= {after:UInt64}, org_id
LIMIT {orgs:UInt64}
"""

# An org's newest queued chunks, each with the models it is queued under. The inner read
# keeps the org's newest rows alone, so the statement holds a few rows however long the
# queue is; the outer one reads every row of those chunks by key, so a chunk queued under
# two models is read with both. A row inserted twice, by a retried batch or a requeue, is
# one chunk's model once.
_QUEUED = """
/* content:embed_queue_read */
SELECT org_id, ns_id, doc_key, content_version, chunk, groupUniqArray(model) AS models,
       max(ins_time) AS queued_at, any(org) AS org, any(namespace) AS namespace
FROM embed_queue
WHERE org_id = {org_id:UInt64} AND model NOT IN {skip_models:Array(String)}
  AND (ns_id, doc_key, content_version, chunk) IN (
      SELECT ns_id, doc_key, content_version, chunk FROM embed_queue
      WHERE org_id = {org_id:UInt64} AND model NOT IN {skip_models:Array(String)}
      ORDER BY ins_time DESC
      LIMIT {rows:UInt64}
  )
GROUP BY org_id, ns_id, doc_key, content_version, chunk
ORDER BY queued_at DESC, ns_id, doc_key, chunk
LIMIT {chunks:UInt64}
"""


def _versions_sql(heads_in: str, segments_in: str) -> str:
    """The segments of the versions asked, each with its version's newest head row: its
    state, and for a live one its source, key number and wrapped key and its sealed text. A
    version whose head is no longer `live` answers its rows with no text, so nothing of it
    is opened. Both tables are read by their keys, which name the versions (`heads_in`,
    `segments_in`, terms over bound parameters). A row stored twice, by a retried insert or
    a replay, holds the same bytes and is read once."""
    return f"""
/* content:embed_drain_versions */
SELECT s.org_id AS org_id, s.ns_id AS ns_id, s.doc_key AS doc_key,
       s.content_version AS content_version, s.chunk AS chunk, s.chunk_count AS chunk_count,
       s.window_start AS window_start, s.window_end AS window_end,
       h.state AS state, h.source_id AS source_id, h.key_no AS key_no,
       if(h.state = 'live', hex(h.wrapped_key), '') AS wrapped_key,
       if(h.state = 'live', base64Encode(s.enc), '') AS enc, s.hidden AS hidden,
       s.hidden_reason AS hidden_reason, s.hidden_passage AS hidden_passage
FROM segments AS s
INNER JOIN (
    SELECT org_id, ns_id, doc_key, content_version,
           toString(argMax(state, head_version)) AS state,
           argMax(source_id, head_version) AS source_id,
           argMax(key_no, head_version) AS key_no,
           argMax(wrapped_key, head_version) AS wrapped_key
    FROM heads
    WHERE {heads_in}
    GROUP BY org_id, ns_id, doc_key, content_version
) AS h ON h.org_id = s.org_id AND h.ns_id = s.ns_id AND h.doc_key = s.doc_key
      AND h.content_version = s.content_version
WHERE {segments_in}
LIMIT 1 BY s.org_id, s.ns_id, s.doc_key, s.content_version, s.chunk
"""


_VERSION = "Tuple(UInt64, UInt64, FixedString(16), UInt64)"
_SEGMENT_VERSION = "Tuple(UInt64, UInt64, UInt64, FixedString(16))"

_ROW = "(org_id, ns_id, doc_key, content_version, chunk, model)"
_ROW_TYPE = "Tuple(UInt64, UInt64, FixedString(16), UInt64, UInt32, String)"

# The tokens the drain sent for an org since `since`, on the shard.
_SPENT = """
/* content:embed_tokens_spent */
SELECT sum(value) AS n FROM metering
WHERE org_id = {org_id:UInt64} AND hour >= {since:DateTime} AND startsWith(metric, {prefix:String})
"""
_TOKENS_PREFIX = "embedding_tokens:"


def tokens_metric(model: str) -> str:
    """The `metering` measure of the tokens the drain sent to the embedder under `model`."""
    return f"{_TOKENS_PREFIX}{model}"


@dataclass(frozen=True)
class Queued:
    """A queued chunk: its key, its org's and namespace's names, the models it is queued
    under and when it was last queued."""

    key: ChunkKey
    org: str
    namespace: str
    models: tuple[str, ...]
    queued_at: datetime

    @property
    def org_id(self) -> int:
        return self.key[0]

    @property
    def version(self) -> VersionKey:
        return self.key[:4]


async def queued_orgs(
    client: ch.ContentShardClient,
    *,
    refused: Collection[str],
    skip_models: Collection[str],
    after: int,
    limit: int,
) -> list[int]:
    """At most `limit` of the shard's orgs with queued chunks, from the one after `after`:
    the orgs of `refused` and the models of `skip_models` left out (`_QUEUED_ORGS`)."""
    params = {
        "skip_orgs": sorted(refused),
        "skip_models": sorted(skip_models),
        "after": after,
        "orgs": limit,
    }
    return [int(r["org_id"]) for r in await client.query_all(_QUEUED_ORGS, params)]


async def queued(
    client: ch.ContentShardClient, org_id: int, *, skip_models: Collection[str], limit: int
) -> list[Queued]:
    """At most `limit` of the org's queued chunks on the shard, newest first, the models of
    `skip_models` left out (`_QUEUED`). Twice `limit` rows hold `limit` chunks: a chunk is
    queued under two models at most while its namespace switches, besides a model the
    switch retired, whose rows its next step deletes."""
    params = {
        "org_id": org_id,
        "skip_models": sorted(skip_models),
        "rows": 2 * limit,
        "chunks": limit,
    }
    rows = await client.query_all(_QUEUED, params)
    return [
        Queued(
            (
                int(r["org_id"]),
                int(r["ns_id"]),
                bytes(r["doc_key"]),
                int(r["content_version"]),
                int(r["chunk"]),
            ),
            str(r["org"]),
            str(r["namespace"]),
            tuple(sorted(r["models"])),
            r["queued_at"],
        )
        for r in rows
    ]


async def versions(
    client: ch.ContentShardClient, keys: Collection[VersionKey]
) -> dict[VersionKey, list[dict[str, Any]]]:
    """Each asked version's segment rows in chunk order, with its newest head's state, and
    for a live one its key columns and sealed text, `enc` as bytes (`_versions_sql`): one
    statement. A version the shard holds no segment or head row of is left out."""
    wanted = sorted(keys)
    heads_in, heads_params = ch_params.one_of(
        "(org_id, ns_id, doc_key, content_version)", wanted, "v", of=_VERSION
    )
    segments_in, segments_params = ch_params.one_of(
        "(s.content_version, s.org_id, s.ns_id, s.doc_key)",
        [(cv, org_id, ns_id, doc_key) for org_id, ns_id, doc_key, cv in wanted],
        "sv",
        of=_SEGMENT_VERSION,
    )
    rows = await client.query_all(
        _versions_sql(heads_in, segments_in), {**heads_params, **segments_params}
    )
    out: dict[VersionKey, list[dict[str, Any]]] = {}
    for r in rows:
        key = (int(r["org_id"]), int(r["ns_id"]), bytes(r["doc_key"]), int(r["content_version"]))
        out.setdefault(key, []).append({**r, "enc": base64.b64decode(r["enc"])})
    for found in out.values():
        found.sort(key=lambda r: int(r["chunk"]))
    return out


async def settle(client: ch.ContentShardClient, rows: Sequence[RowKey]) -> None:
    """Delete the queue rows `rows`: the ones a batch settled, whose vector landed or was
    dropped. A row queued again since holds the same chunk version and model, which the
    batch embedded."""
    for where, params in ch_params.one_of_by_statement(_ROW, sorted(set(rows)), "k", of=_ROW_TYPE):
        await client.execute(
            f"/* content:embed_queue_settle */ DELETE FROM embed_queue WHERE {where}", params
        )


def metering_row(
    org_id: int, ns_id: int, org: str, namespace: str, metric: str, value: int
) -> dict[str, Any]:
    """A `metering` row of the namespace in the current hour."""
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        "org": org,
        "namespace": namespace,
        "hour": hour,
        "metric": metric,
        "value": value,
    }


async def meter(client: ch.ContentShardClient, rows: Sequence[dict[str, Any]]) -> None:
    """Insert a batch's `metering` rows on the shard."""
    if rows:
        await client.insert("metering", list(rows))


async def spent(client: ch.ContentShardClient, org_id: int, since: datetime) -> int:
    """The tokens the drain sent for the org on the shard in the hours from `since`."""
    params = {"org_id": org_id, "since": since.replace(tzinfo=None), "prefix": _TOKENS_PREFIX}
    rows = await client.query_all(_SPENT, params)
    return int(rows[0]["n"] or 0) if rows else 0
