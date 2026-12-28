"""The statements and rows of a content shard's vectors of record and of a namespace's change
of embedding model (docs/architecture/content-shards.md#vectors-of-record). Each statement
runs on the shard's client (`ch.ContentShardClient`), which sends it as a decision, and
starts with its marker. `vectors` is keyed `(content_version, org_id, ns_id, doc_key,
chunk, model)`, so a keyed read names its content version first."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final, NamedTuple

import numpy as np

from server.core import ch
from server.knowledge.domain.content_vectors import Int8Vector, StoredVector

# A delete on `vectors` writes a patch part, never a rewrite of the compact part it deletes
# from, and fails rather than fall back to one
# (docs/architecture/content-shards.md#a-change-of-model).
PATCH_DELETE: Final = {"lightweight_delete_mode": "lightweight_update_force"}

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
_LIVE = (
    "SELECT doc_key, content_version FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "GROUP BY doc_key, content_version HAVING argMax(state, head_version) = 'live'"
)
# Each chunk of a live version during a change of model, whether it has a vector under the
# serving model and under the new one and whether it is queued under the new one, with the
# identity of its segment. The union's flags are named apart from the aggregates, which
# would shadow them.
_CHUNKS = (
    "SELECT doc_key, content_version, chunk, max(s) AS seg, max(sv) AS served, max(v) AS vec, "
    "max(q) AS queued, anyIf(org, s = 1) AS org, anyIf(namespace, s = 1) AS namespace, "
    "anyIf(agent, s = 1) AS agent, anyIf(user_id, s = 1) AS user_id, "
    "anyIf(session_id, s = 1) AS session_id FROM ("
    "SELECT doc_key, content_version, chunk, 1 AS s, 0 AS sv, 0 AS v, 0 AS q, org, namespace, "
    "agent, user_id, session_id FROM segments "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    f"AND (doc_key, content_version) IN ({_LIVE}) "
    "UNION ALL SELECT doc_key, content_version, chunk, 0, model = {serving:String}, "
    "model = {model:String}, 0, '', '', '', '', '' FROM vectors "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model IN ({serving:String}, {model:String}) "
    "UNION ALL SELECT doc_key, content_version, chunk, 0, 0, 0, 1, '', '', '', '', '' "
    "FROM embed_queue "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}"
    ") GROUP BY doc_key, content_version, chunk"
)
_BACKFILL = (
    "/* content:chunks_without_vector */ SELECT countIf(served = 1 AND vec = 0) AS behind, "
    "countIf(served = 0) AS unserved, countIf(vec = 0) AS unembedded, "
    f"countIf(vec = 0 AND queued = 0) AS unqueued FROM ({_CHUNKS}) WHERE seg = 1"
)
# Queued at their version's own time, so a drain that takes the newest first takes the
# namespace's new writes ahead of them.
_REQUEUE = (
    "/* content:requeue_chunks */ INSERT INTO embed_queue (org_id, ns_id, doc_key, "
    "content_version, chunk, model, org, namespace, agent, user_id, session_id, ins_time) "
    "SELECT {org_id:UInt64}, {ns_id:UInt64}, doc_key, content_version, chunk, {model:String}, "
    "org, namespace, agent, user_id, session_id, "
    f"fromUnixTimestamp64Nano(toInt64(content_version)) FROM ({_CHUNKS}) "
    "WHERE seg = 1 AND vec = 0 AND queued = 0"
)
_UNEMBEDDED = (
    "/* content:unembedded_chunks */ SELECT sum(value) AS n FROM metering "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND metric = {metric:String}"
)
# Whether the namespace has a chunk queued under the model: a read of the key's prefix.
_ANY_QUEUED = (
    "/* content:any_queued */ SELECT 1 AS queued FROM embed_queue "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String} "
    "LIMIT 1"
)

# A model's space of a namespace on the shard, one lightweight delete a table: its vectors
# (a patch part), its queued chunks, its centres, then its codes.
_DELETE_VECTORS = (
    "/* content:model_space_delete */ DELETE FROM vectors WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND model = {model:String}"
)
_DELETE_QUEUED = (
    "/* content:model_space_delete */ DELETE FROM embed_queue WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND model = {model:String}"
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
    vector: Int8Vector,
    input_hmac: bytes,
    *,
    hidden: bool,
    hidden_passage: int,
) -> dict[str, Any]:
    """The `vectors` row of a chunk version under `model`: its int8 vector, its scale and
    the digest of its embedding input as plain columns, with its chunk's `hidden` flag and
    passage."""
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        "doc_key": doc_key,
        "content_version": content_version,
        "chunk": chunk,
        "model": model,
        "vector": vector.values.tolist(),
        "scale": vector.scale,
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
    rows = await client.query_all(
        _UNEMBEDDED, {"org_id": org_id, "ns_id": ns_id, "metric": unembedded_metric(model)}
    )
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
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    row = {
        "org_id": org_id,
        "ns_id": ns_id,
        "hour": hour,
        "metric": unembedded_metric(model),
        "value": delta,
        "org": org,
        "namespace": namespace,
    }
    await client.insert("metering", [row])


async def any_queued(client: ch.ContentShardClient, org_id: int, ns_id: int, model: str) -> bool:
    """Whether the namespace has a chunk on the shard queued under `model`."""
    return bool(await client.query_all(_ANY_QUEUED, _space(org_id, ns_id, model)))


class Backfill(NamedTuple):
    """An exact read of a namespace's live chunks on a shard while it changes model."""

    # With a vector under the serving model and none under the new one.
    behind: int
    # With no vector under the serving model.
    unserved: int
    # With no vector under the new model, and of those, the ones not queued for one.
    unembedded: int
    unqueued: int


def _switch(org_id: int, ns_id: int, serving: str, model: str) -> dict[str, Any]:
    return {**_space(org_id, ns_id, model), "serving": serving}


async def backfill(
    client: ch.ContentShardClient, org_id: int, ns_id: int, serving: str, model: str
) -> Backfill:
    """What the namespace's space under `model` on the shard lacks beside its space under
    `serving`: an exact read of its segments, heads, vectors and queue."""
    (row,) = await client.query_all(_BACKFILL, _switch(org_id, ns_id, serving, model))
    return Backfill(*(int(row[name]) for name in Backfill._fields))


async def requeue(
    client: ch.ContentShardClient, org_id: int, ns_id: int, serving: str, model: str
) -> int:
    """Queue under `model` each live chunk of the namespace on the shard that has no vector
    under it and is not queued for one, during its change from `serving`: the chunks
    queued."""
    return await client.execute(_REQUEUE, _switch(org_id, ns_id, serving, model), dedup=False)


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
    shard, the vectors by a patch part, and take its `metering` count of chunks without a
    vector under `model` back to 0, so a later switch to `model` starts from an exact read.
    Each delete names `(org_id, ns_id, model)`, so it reads the namespace's partition,
    other namespaces' rows in it included, once a switch."""
    params = _space(org_id, ns_id, model)
    await client.execute(_DELETE_VECTORS, params, settings=PATCH_DELETE)
    await client.execute(_DELETE_QUEUED, params)
    await client.execute(_DELETE_CENTRES, params)
    await client.execute(_DELETE_CODES, params)
    counted = await unembedded(client, org_id, ns_id, model)
    if counted:
        await count_unembedded(client, org_id, ns_id, model, -counted, org=org, namespace=namespace)
