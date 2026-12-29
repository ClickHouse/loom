"""The statements and rows of a content shard's vectors of record and of a namespace's change
of embedding model (docs/architecture/content-shards.md#vectors-of-record). Each statement
runs on the shard's client (`ch.ContentShardClient`), which sends it as a decision, and
starts with its marker. `vectors` is keyed `(content_version, org_id, ns_id, doc_key,
chunk, model)`, so a keyed read names its content version first."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any, Final, NamedTuple

import numpy as np

from server.core import ch
from server.knowledge.domain.content_vectors import Int8Vector, StoredVector
from server.knowledge.store import content_metering

# The vectors of one version of a document under one model: the reuse read, which names
# the version's key prefix, so it reads only the parts holding that version's rows.
_OF_VERSION = (
    "/* content:vectors_of_version */ SELECT chunk, vector, scale, "
    "hex(input_hmac) AS input_hmac FROM vectors "
    "WHERE content_version = {content_version:UInt64} AND org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND doc_key = {doc_key:FixedString(16)} "
    "AND model = {model:String}"
)

# A namespace's live versions on the shard: each one's newest head row is `live`.
LIVE_VERSIONS = (
    "SELECT doc_key, content_version FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "GROUP BY doc_key, content_version HAVING argMax(state, head_version) = 'live'"
)
# The namespace's live chunks on the shard: the segments of its live versions.
LIVE_CHUNKS = (
    "FROM segments WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    f"AND (doc_key, content_version) IN ({LIVE_VERSIONS})"
)
# Each live chunk during a change of model, whether it has a vector under the serving model
# and under the new one and whether it is queued under each, beside both models' `metering`
# counts of chunks without a vector, read in the same statement. A chunk with no vector
# under the new model and not queued for one is `unqueued` when the serving space has its
# vector or has it queued: a chunk outside its org's embedding cap has neither, and is never
# queued. A chunk the new model refused as too long, its row parked at queued time zero
# (`embed_queue.park`), is not `behind`: the new space holds all it ever will of it. The
# union's flags are named apart from the aggregates, which would shadow them.
_BACKFILL = (
    "/* content:chunks_without_vector */ "
    "SELECT countIf(served = 1 AND vec = 0 AND too_long = 0) AS behind, "
    "countIf(served = 0) AS unserved, countIf(vec = 0) AS unembedded, "
    "countIf((served = 1 OR serving_queued = 1) AND vec = 0 AND queued = 0) AS unqueued, "
    "(SELECT sum(value) FROM metering WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND hour = {count_hour:DateTime('UTC')} "
    "AND metric = {serving_metric:String}) AS counted_unserved, "
    "(SELECT sum(value) FROM metering WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND hour = {count_hour:DateTime('UTC')} "
    "AND metric = {metric:String}) AS counted_unembedded FROM ("
    "SELECT max(sv) AS served, max(v) AS vec, max(q) AS queued, max(sq) AS serving_queued, "
    "max(p) AS too_long FROM ("
    "SELECT doc_key, content_version, chunk, 1 AS s, 0 AS sv, 0 AS v, 0 AS q, 0 AS sq, 0 AS p "
    f"{LIVE_CHUNKS} "
    "UNION ALL SELECT doc_key, content_version, chunk, 0, model = {serving:String}, "
    "model = {model:String}, 0, 0, 0 FROM vectors "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model IN ({serving:String}, {model:String}) "
    "UNION ALL SELECT doc_key, content_version, chunk, 0, 0, 0, model = {model:String}, "
    "model = {serving:String}, model = {model:String} AND ins_time = toDateTime64(0, 3) "
    "FROM embed_queue WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model IN ({serving:String}, {model:String})"
    ") GROUP BY doc_key, content_version, chunk HAVING max(s) = 1)"
)
# Each live chunk `_BACKFILL` counts `unqueued`: a group of the union holding its segment's
# row (1), which names it, and its serving vector's or its queue row under the serving model
# (2), and no row of the new model's (0). Queued beside its queue row under the serving
# model, at that row's time, so the drain reads them together; or, when the drain cannot
# take that row (`beside` false), at the requeue's time, from when the drain can take it, so
# a chunk queued under both at one time is the writer's (`embed_queue.backlog`); else at its
# version's own time, so a drain that takes the newest first takes the namespace's new
# writes ahead of it.
_REQUEUE = (
    "/* content:requeue_chunks */ INSERT INTO embed_queue (org_id, ns_id, doc_key, "
    "content_version, chunk, model, org, namespace, agent, user_id, session_id, ins_time) "
    "SELECT {org_id:UInt64}, {ns_id:UInt64}, doc_key, content_version, chunk, {model:String}, "
    "anyIf(org, s = 1), anyIf(namespace, s = 1), anyIf(agent, s = 1), "
    "anyIf(user_id, s = 1), anyIf(session_id, s = 1), "
    "multiIf(max(t) = toDateTime64(0, 3), fromUnixTimestamp64Nano(toInt64(content_version)), "
    "{beside:Bool}, max(t), fromUnixTimestamp64Milli({now:Int64})) FROM ("
    "SELECT doc_key, content_version, chunk, 1 AS s, org, namespace, agent, user_id, "
    f"session_id, toDateTime64(0, 3) AS t {LIVE_CHUNKS} "
    "UNION ALL SELECT doc_key, content_version, chunk, if(model = {serving:String}, 2, 0), "
    "'', '', '', '', '', toDateTime64(0, 3) FROM vectors "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model IN ({serving:String}, {model:String}) "
    "UNION ALL SELECT doc_key, content_version, chunk, if(model = {serving:String}, 2, 0), "
    "'', '', '', '', '', ins_time FROM embed_queue "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model IN ({serving:String}, {model:String})"
    ") GROUP BY doc_key, content_version, chunk "
    "HAVING countIf(s = 1) > 0 AND countIf(s = 2) > 0 AND countIf(s = 0) = 0"
)
# A namespace's count of chunks without a vector under a model, its deltas under one hour
# (`content_metering.COUNT_HOUR`), so the read is by key.
_UNEMBEDDED = (
    "/* content:unembedded_chunks */ SELECT sum(value) AS n FROM metering "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND hour = {count_hour:DateTime('UTC')} AND metric = {metric:String}"
)
# Whether the namespace has a chunk queued under the new model and not under the serving
# one, a parked row left out. A chunk queued under both is two neighbouring keys, at one
# time, so a read of the org's queue in key order stops at the first chunk queued under the
# new model alone.
_QUEUED_ALONE = (
    "/* content:queued_alone */ SELECT 1 AS queued FROM embed_queue "
    "WHERE org_id = {org_id:UInt64} AND ins_time > toDateTime64(0, 3) "
    "AND ns_id = {ns_id:UInt64} AND model IN ({serving:String}, {model:String}) "
    "GROUP BY org_id, ins_time, ns_id, doc_key, content_version, chunk "
    "HAVING countIf(model = {serving:String}) = 0 LIMIT 1"
)
_IN_ORDER: Final = {"optimize_aggregation_in_order": 1}

# A model's space of a namespace on the shard, one lightweight delete a table: its vectors
# (a patch part), its queued chunks, its centres, then its codes. The queue's delete takes
# the namespace's parked rows too: they keep a switch from queueing again a chunk its model
# refused, and a space is deleted once that switch flipped or a boot redirected it.
_DELETE_VECTORS = (
    "/* content:model_space_delete */ DELETE FROM vectors WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND model = {model:String}"
)
_DELETE_QUEUED = (
    "/* content:model_space_delete */ DELETE FROM embed_queue WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND (model = {model:String} OR ins_time = toDateTime64(0, 3))"
)
_DELETE_CENTRES = (
    "/* content:model_space_delete */ DELETE FROM vector_centres "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}"
)
_DELETE_CODES = (
    "/* content:model_space_delete */ DELETE FROM vector_codes "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}"
)


def unembedded_metric(model: str) -> str:
    """The `metering` measure of a namespace's chunks without a vector under `model`: a
    sum of signed deltas, kept per model so a switch reads the space it builds."""
    return f"unembedded_chunks:{model}"


def _space(org_id: int, ns_id: int, model: str) -> dict[str, Any]:
    return {"org_id": org_id, "ns_id": ns_id, "model": model}


def vector_row(
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    content_version: int,
    chunk: int,
    model: str,
    values: Sequence[int],
    scale: float,
    input_hmac: bytes,
    *,
    hidden: bool,
    hidden_passage: int,
) -> dict[str, Any]:
    """The `vectors` row of a chunk version under `model`: its int8 values, its scale and
    the digest of its embedding input as plain columns, with its chunk's `hidden` flag and
    passage."""
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        "doc_key": doc_key,
        "content_version": content_version,
        "chunk": chunk,
        "model": model,
        "vector": list(values),
        "scale": scale,
        "input_hmac": input_hmac,
        "hidden": int(hidden),
        "hidden_passage": hidden_passage,
    }


async def of_version(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    content_version: int,
    model: str,
) -> list[StoredVector]:
    """The vectors of record of one version of a document under `model`."""
    rows = await client.query_all(
        _OF_VERSION,
        {**_space(org_id, ns_id, model), "doc_key": doc_key, "content_version": content_version},
    )
    return [
        StoredVector(
            int(r["chunk"]),
            Int8Vector(np.asarray(r["vector"], dtype=np.int8), float(r["scale"])),
            bytes.fromhex(str(r["input_hmac"])),
        )
        for r in rows
    ]


async def unembedded(client: ch.ContentShardClient, org_id: int, ns_id: int, model: str) -> int:
    """The namespace's chunks on the shard without a vector under `model`, as `metering`
    counts them (`unembedded_metric`)."""
    params = {
        "org_id": org_id,
        "ns_id": ns_id,
        "count_hour": content_metering.COUNT_HOUR,
        "metric": unembedded_metric(model),
    }
    rows = await client.query_all(_UNEMBEDDED, params)
    return int(rows[0]["n"] or 0) if rows else 0


async def count_unembedded(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    delta: int,
    *,
    org: str,
    namespace: str,
) -> None:
    """Add `delta` to the namespace's `metering` count of chunks without a vector under
    `model` on the shard."""
    row = content_metering.count_row(org_id, ns_id, org, namespace, unembedded_metric(model), delta)
    await client.insert("metering", [row])


async def queued_alone(
    client: ch.ContentShardClient, org_id: int, ns_id: int, serving: str, model: str
) -> bool:
    """Whether the namespace has a chunk on the shard queued under `model` and not under
    `serving`: one a switch queued, or one the writer queued under both whose serving
    vector landed first."""
    params = {**_space(org_id, ns_id, model), "serving": serving}
    return bool(await client.query_all(_QUEUED_ALONE, params, settings=_IN_ORDER))


class Backfill(NamedTuple):
    """An exact read of a namespace's live chunks on a shard while it changes model."""

    # With a vector under the serving model and none under the new one.
    behind: int
    # With no vector under the serving model.
    unserved: int
    # With no vector under the new model, and of those, the ones not queued for one that
    # the serving space has or waits for.
    unembedded: int
    unqueued: int
    # What `metering` counts of `unserved` and of `unembedded`.
    counted_unserved: int
    counted_unembedded: int


async def backfill(
    client: ch.ContentShardClient, org_id: int, ns_id: int, serving: str, model: str
) -> Backfill:
    """What the namespace's space under `model` on the shard lacks beside its space under
    `serving`: an exact read of its segments, heads, vectors, queue and counts."""
    params = {
        **_space(org_id, ns_id, model),
        "serving": serving,
        "serving_metric": unembedded_metric(serving),
        "metric": unembedded_metric(model),
        "count_hour": content_metering.COUNT_HOUR,
    }
    (row,) = await client.query_all(_BACKFILL, params)
    return Backfill(*(int(row[name]) for name in Backfill._fields))


async def requeue(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    serving: str,
    model: str,
    *,
    beside: bool,
) -> int:
    """Queue under `model` each live chunk of the namespace on the shard that has a vector
    under `serving` or is queued for one, has none under `model` and is not queued for one:
    the chunks queued. One queued under `serving` is queued beside that row, at its time,
    when `beside`, else now (`_REQUEUE`)."""
    params = {
        **_space(org_id, ns_id, model),
        "serving": serving,
        "beside": beside,
        "now": time.time_ns() // 1_000_000,
    }
    return await client.execute(_REQUEUE, params, dedup=False)


async def delete_space(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    *,
    org: str,
    namespace: str,
) -> None:
    """Delete the namespace's vectors, queued chunks, centres and codes under `model` on the
    shard, the vectors by a patch part, with its parked queue rows (`embed_queue.park`),
    and take its `metering` count of chunks without a vector under `model` back to 0, so a
    later switch to `model` starts from an exact read. Each delete names `(org_id, ns_id,
    model)`, so it reads the namespace's partition, other namespaces' rows in it included,
    once a switch."""
    params = _space(org_id, ns_id, model)
    await client.execute(_DELETE_VECTORS, params, settings=ch.SHARD_PATCH_DELETE)
    await client.execute(_DELETE_QUEUED, params)
    await client.execute(_DELETE_CENTRES, params)
    await client.execute(_DELETE_CODES, params)
    counted = await unembedded(client, org_id, ns_id, model)
    if counted:
        await count_unembedded(client, org_id, ns_id, model, -counted, org=org, namespace=namespace)
