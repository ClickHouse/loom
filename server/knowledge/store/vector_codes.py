"""The statements and rows of a content shard's vector search: code rows, centre
generations, bitmap rows and their rebuild (docs/architecture/content-shards.md#code-rows).
Each statement runs on the shard's client (`ch.ContentShardClient`), which sends it as a
decision, and starts with its marker. The read of the vectors a batch codes again is a read
by key and sends `ch.SHARD_KEYED_READ`; the centres' reads and the rebuild's keep the
defaults.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any
from uuid import UUID

import numpy as np

from server.core import ch, ch_params, governance_journal
from server.knowledge.domain.access_groups import (
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    BitmapRow,
    Group,
    bitmap_entries,
    bitmap_rows,
)
from server.knowledge.domain.content_vectors import sign_code
from server.knowledge.domain.vector_lists import (
    FINE,
    Centres,
    ChunkVector,
    Generation,
    centres_of,
)
from server.knowledge.store import access_groups as group_store

# Each generation of the namespace's centres on the shard, by model: whether its complete
# row is stored, and its rows' newest `ins_time`, which a recomputed centre moves.
_GENERATIONS = (
    "/* content:vector_generations */ SELECT model, generation, max(complete) AS complete, "
    "max(ins_time) AS newest FROM vector_centres "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY model, generation"
)
# A generation's fine centres, the newest row of each list: a recompute inserts a centre's
# new row before it deletes the old one.
_CENTRES = (
    "/* content:vector_centres */ SELECT list, centre, scale FROM vector_centres "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String} "
    "AND generation = {generation:UInt8} AND level = {level:UInt8} AND complete = 0 "
    "ORDER BY list, ins_time DESC LIMIT 1 BY list"
)
# The stored vectors of versions a batch codes again, named content version first, as
# `vectors`' key leads, so each version's rows are read from the parts holding it.
_TO_CODE = (
    "/* content:vectors_to_code */ SELECT hex(doc_key) AS doc_key_hex, content_version, chunk, "
    "model, vector FROM vectors WHERE content_version IN {versions:Array(UInt64)} "
    "AND org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND (doc_key, content_version) IN {keys:Array(Tuple(FixedString(16), UInt64))} "
    "AND model IN {models:Array(String)} LIMIT 1 BY content_version, doc_key, chunk, model"
)

# The bitmap rows holding any of the indexes given.
_HOLDERS = (
    "/* content:bitmap_holders */ SELECT hex(principal) AS principal_hex, source "
    "FROM access_principal_groups WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "GROUP BY principal, source "
    "HAVING bitmapHasAny(groupBitmapMergeState(groups), bitmapBuild({indexes:Array(UInt32)}))"
)
# The namespace's code rows on the shard by group index: a count over every generation and
# model, so the counts stay an upper bound.
_CODED = (
    "/* content:bitmap_rebuild_counts */ SELECT group_index, count() AS n FROM vector_codes "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY group_index"
)


def _key(org_id: int, ns_id: int) -> dict[str, Any]:
    return {"org_id": org_id, "ns_id": ns_id}


def code_row(
    org_id: int, ns_id: int, vector: ChunkVector, *, list_: int, group_index: int
) -> dict[str, Any]:
    """The `vector_codes` row of `vector`: its sign code's words, its IVF list `list_` and
    its version's access-group index, with the ids and no identity strings."""
    return {
        **_key(org_id, ns_id),
        "model": vector.model,
        "list": list_,
        "doc_key": vector.doc_key,
        "content_version": vector.content_version,
        "chunk": vector.chunk,
        "code": list(sign_code(vector.values)),
        "group_index": group_index,
    }


def bitmap_row(org_id: int, ns_id: int, row: BitmapRow) -> dict[str, Any]:
    """The `access_principal_groups` row of `row`: its indexes go in `indexes`, which the
    table folds into `groups`."""
    return {
        **_key(org_id, ns_id),
        "principal": row.principal,
        "source": row.source,
        "indexes": list(row.indexes),
        "row_count": row.row_count,
    }


async def generations(client: ch.ContentShardClient, org_id: int, ns_id: int) -> list[Generation]:
    """Every generation of the namespace's centres on the shard, under each model: one
    small read of `vector_centres` by its key's prefix."""
    rows = await client.query_all(_GENERATIONS, _key(org_id, ns_id))
    return [
        Generation(str(r["model"]), int(r["generation"]), bool(r["complete"]), r["newest"])
        for r in rows
    ]


async def centres(
    client: ch.ContentShardClient, org_id: int, ns_id: int, model: str, generation: int
) -> Centres:
    """Generation `generation`'s fine centres under `model`, the newest row of each list."""
    rows = await client.query_all(
        _CENTRES,
        {**_key(org_id, ns_id), "model": model, "generation": generation, "level": FINE},
    )
    return centres_of(generation, [(int(r["list"]), r["centre"], float(r["scale"])) for r in rows])


async def vectors_of(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    versions: Collection[tuple[bytes, int]],
    models: Sequence[str],
) -> list[ChunkVector]:
    """The stored vectors under `models` of each of `versions` (doc_key, content_version),
    one a chunk and model: a read by key, which names each version's content version
    first."""
    found: list[ChunkVector] = []
    for part in ch_params.chunks(sorted(set(versions))):
        params = {
            **_key(org_id, ns_id),
            "versions": sorted({cv for _, cv in part}),
            "keys": part,
            "models": list(models),
        }
        rows = await client.query_all(_TO_CODE, params, settings=ch.SHARD_KEYED_READ)
        found += [
            ChunkVector(
                bytes.fromhex(str(r["doc_key_hex"])),
                int(r["content_version"]),
                int(r["chunk"]),
                str(r["model"]),
                np.asarray(r["vector"], dtype=np.int8),
            )
            for r in rows
        ]
    return found


def _rebuilt(
    holders: set[tuple[bytes, UUID]],
    groups: Iterable[tuple[Group, int]],
    coded: Mapping[int, int],
) -> list[BitmapRow]:
    """The holders' rows recomputed from the groups the namespace keeps, each at an index a
    bucket gave it, as a batch writes them (`bitmap_entries`); a holder no group names any
    more gets no row."""
    entries = [
        e
        for group, index in groups
        for e in bitmap_entries(group, index)
        if (e.principal, e.source) in holders
    ]
    return bitmap_rows(entries, coded)


async def rebuild_bitmaps(
    client: ch.ContentShardClient, org_id: int, ns_id: int, indexes: Collection[int]
) -> int:
    """After the compaction pass deleted the groups that held `indexes`, under the writer
    leases it holds: delete every bitmap row holding one of them and insert it again from
    the groups the namespace keeps and their members, each with its count of the
    namespace's code rows under its indexes, so a take that issues one of those indexes
    again finds no bitmap holding it. An aggregate bitmap drops no index, so a row is
    deleted whole. A page of groups can name more holders than one form field carries, so
    the holders' keys take as many parameters as they need (`ch_params.one_of`), in one
    delete that sends them as form fields. The rows rebuilt."""
    if not indexes:
        return 0
    key = _key(org_id, ns_id)
    holders: set[tuple[bytes, UUID]] = set()
    for part in ch_params.chunks(sorted(indexes)):
        found = await client.query_all(_HOLDERS, {**key, "indexes": part})
        holders |= {(bytes.fromhex(str(r["principal_hex"])), UUID(str(r["source"]))) for r in found}
    if not holders:
        return 0
    groups = await group_store.groups_holding(
        client,
        org_id,
        ns_id,
        sources={s for p, s in holders if p in (PRINCIPAL_ALL, PRINCIPAL_NAMESPACE)},
        principals={p for p, _ in holders} - {PRINCIPAL_ALL, PRINCIPAL_NAMESPACE},
    )
    coded = {int(r["group_index"]): int(r["n"]) for r in await client.query_all(_CODED, key)}
    rows = _rebuilt(holders, groups, coded)
    keys, bound = ch_params.one_of(
        "(principal, source)", sorted(holders), "keys", of="Tuple(FixedString(16), UUID)"
    )
    delete = (
        "/* content:bitmap_rebuild */ DELETE FROM access_principal_groups "
        f"WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} AND {keys}"
    )
    with governance_journal.not_journalled("knowledge.bitmap_rebuild"):
        await client.execute(delete, {**key, **bound}, form_params=True)
    await client.insert("access_principal_groups", [bitmap_row(org_id, ns_id, r) for r in rows])
    return len(rows)
