"""The statements and rows of a content shard's vector search: code rows, centre
generations, bitmap rows and their rebuild (docs/architecture/content-shards.md#code-rows),
a slice's training, centre recompute and coverage
(docs/architecture/content-shards.md#training), the vector leg, its rescoring and the
forced merge of the codes (docs/architecture/content-shards.md#the-vector-leg), and the
recall check's exact top 10 and counts (docs/architecture/content-shards.md#the-recall-check).
Each statement runs on the shard's client (`ch.ContentShardClient`), which sends it as a
decision, and starts with its marker. The reads by key send `ch.SHARD_KEYED_READ`: the
vectors a batch codes again, a slice's marks, the slices' plan and rescoring. The centres'
reads, the rebuild's, a training's scans, the leg, which scans the codes, and the recall
check's scans keep the defaults. The leg, rescoring and the recall check's exact top 10
carry the query, so they run with `LOG_TEXT_CUT`.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import AsyncGenerator, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

import numpy as np
from clickhouse_connect.driver.external import ExternalData

from server.core import ch, ch_params, ch_stream, governance_journal
from server.core.ch_errors import error_code
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.insights.domain.analysis import LOG_TEXT_CUT
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    AccessScope,
    BitmapRow,
    Group,
    bitmap_entries,
    bitmap_rows,
)
from server.knowledge.domain.content_vectors import (
    QUERY_BITS,
    QueryWords,
    query_levels,
    sign_code,
)
from server.knowledge.domain.vector_lists import (
    COARSE,
    COMPLETE,
    FINE,
    GENERATION_SHIFT,
    LISTS_PER_GENERATION,
    UNTRAINED_LIST,
    Candidate,
    Centres,
    ChunkVector,
    Generation,
    Key,
    RecallWindow,
    Rescored,
    Slice,
    SliceStats,
    centres_of,
    newest_lists,
)
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import content_metering
from server.knowledge.store.content_postings import DOC_KEY8
from server.knowledge.store.content_vectors import unembedded_metric

# The `pass_marks` passes a slice's training reads and writes: its own mark, the masking
# pass's watermark, which the mark records, and the probes the recall check raised a space
# to, one pass a model (`probes_pass`).
TRAINING: Final = "training"
MASKING: Final = "masking"
_PROBES: Final = "probes:"
# A code row's document key's first 8 bytes, which place it in its writer bucket.
_DOC_KEY8: Final = DOC_KEY8.format("doc_key")


def probes_pass(model: str) -> str:
    """The `pass_marks` pass of the probes the recall check raised the slice's space under
    `model` to: kept per model, so a raise measured under one model never applies to
    another."""
    return _PROBES + model


# Each generation of the namespace's centres on the shard, by model: whether its complete
# row is stored, the rows and lists that row records and its `ins_time`, and its rows'
# newest `ins_time`, which a recomputed centre moves.
_GENERATIONS = (
    "/* content:vector_generations */ SELECT model, generation, max(complete) AS complete, "
    "maxIf(vector_centres.rows, vector_centres.complete = 1) AS rows, "
    "maxIf(vector_centres.list, vector_centres.complete = 1) AS lists, "
    "maxIf(ins_time, vector_centres.complete = 1) AS completed, "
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


# The namespace's code rows on the shard by model and generation: how many rows each
# generation's lists hold, which a training check compares with its complete row's.
_SLICE_ROWS = (
    "/* content:slice_rows */ SELECT model, bitShiftRight(list, {shift:UInt8}) AS generation, "
    "count() AS n FROM vector_codes WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "GROUP BY model, generation"
)
_MARKS = (
    "/* content:slice_marks */ SELECT pass, watermark, probes, cleared, nonce, ins_time "
    "FROM pass_marks FINAL WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND pass IN {passes:Array(String)}"
)
# The width of the namespace's vectors under a model, from its first stored row.
_WIDTH = (
    "/* content:vector_width */ SELECT length(vector) AS dim FROM vectors "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String} "
    "LIMIT 1"
)
# A training's sample: the namespace's vectors under the model, picked by their key's hash.
# A scan, with the default read settings: `vectors` leads with the content version, so it
# reads the namespace's partition.
_SAMPLE = (
    "/* content:training_sample */ SELECT CAST(vector AS Array(Float32)) AS vec FROM vectors "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String} "
    "AND length(vector) = {dim:UInt32} "
    "AND cityHash64(doc_key, content_version, chunk, {seed:UInt64}) % {of:UInt64} < {take:UInt64} "
    "LIMIT {take:UInt64}"
)
# Past a page's last key, in `vector_codes`' key order, as conditions on its key columns
# that the primary index reads; `from_start` passes every key, for a scan's first page.
_AFTER_CODE = (
    "{from_start:Bool} OR list > {at_list:UInt32} "
    "OR (list = {at_list:UInt32} AND doc_key > {at_doc:FixedString(16)}) "
    "OR (list = {at_list:UInt32} AND doc_key = {at_doc:FixedString(16)} "
    "AND (content_version, chunk) > ({at_version:UInt64}, {at_chunk:UInt32}))"
)
# A page of a generation's code rows under a model, in key order, the newest row of each
# key, each with its int8 vector read by key, the versions taken from the code rows, as
# `vectors`' key leads. A code row whose vector is gone, or of another width, comes with
# `found` 0 and zero values, so the page's last key still moves the next page on. A
# training's re-list and a centre recompute read so; both are background scans and keep the
# default read settings.
_CODE_PAGE = (
    "/* content:code_page */ WITH page AS (SELECT list, doc_key, content_version, chunk, "
    "group_index, ins_time FROM vector_codes WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND model = {model:String} AND list >= {first:UInt32} "
    "AND list <= {last:UInt32} AND (" + _AFTER_CODE + ") "
    "ORDER BY list, doc_key, content_version, chunk, ins_time DESC "
    "LIMIT 1 BY list, doc_key, content_version, chunk LIMIT {rows:UInt64}) "
    "SELECT c.list, c.doc_key, c.content_version, c.chunk, c.group_index, "
    "toUnixTimestamp64Milli(c.ins_time) AS ins_ms, length(x.vector) = {dim:UInt32} AS found, "
    "CAST(if(found, x.vector, arrayWithConstant({dim:UInt32}, toInt8(0))) AS Array(Float32)) "
    "AS vec FROM page AS c LEFT JOIN (SELECT doc_key, content_version, chunk, vector "
    "FROM vectors WHERE content_version IN (SELECT content_version FROM page) "
    "AND org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String} "
    "LIMIT 1 BY content_version, doc_key, chunk) AS x ON c.doc_key = x.doc_key "
    "AND c.content_version = x.content_version AND c.chunk = x.chunk "
    "ORDER BY c.list, c.doc_key, c.content_version, c.chunk"
)
_CODE_PAGE_ROW: Final = (
    ("list", "<u4"),
    ("doc_key", "V16"),
    ("content_version", "<u8"),
    ("chunk", "<u4"),
    ("group_index", "<u4"),
    ("ins_ms", "<i8"),
    ("found", "u1"),
    ("vec", ch_stream.VECTOR),
)
# Of the keys of the external table `wanted`, those a code row holds, each with its newest
# `ins_time`: a read by `vector_codes`' key.
_HELD_KEYS = (
    "/* content:held_codes */ SELECT list, hex(doc_key) AS doc_key_hex, content_version, "
    "chunk, toUnixTimestamp64Milli(max(ins_time)) AS ins_ms FROM vector_codes "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String} "
    "AND (list, doc_key, content_version, chunk) IN (SELECT list, "
    "toFixedString(unhex(doc_key_hex), 16), content_version, chunk FROM wanted) "
    "GROUP BY list, doc_key, content_version, chunk"
)
_WANTED: Final = [
    "list UInt32",
    "doc_key_hex String",
    "content_version UInt64",
    "chunk UInt32",
]
# A generation's centres, the newest row of each, as a recompute replaces them: each fine
# centre's coarse list, and the width of the centres.
_LAYOUT = (
    "/* content:centre_layout */ SELECT level, list, parent, length(centre) AS dim "
    "FROM vector_centres WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model = {model:String} AND generation = {generation:UInt8} "
    "AND level IN {levels:Array(UInt8)} AND complete = 0 "
    "ORDER BY level, list, ins_time DESC LIMIT 1 BY level, list"
)
_NEWEST_CENTRE = (
    "/* content:centre_newest */ SELECT toUnixTimestamp64Milli(max(ins_time)) AS ins_ms "
    "FROM vector_centres WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model = {model:String} AND generation = {generation:UInt8} AND complete = 0"
)
# The centres a recompute replaced: its own rows are the generation's newest.
_DELETE_REPLACED = (
    "/* content:centre_recompute */ DELETE FROM vector_centres WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND model = {model:String} AND generation = {generation:UInt8} "
    "AND complete = 0 AND ins_time < fromUnixTimestamp64Milli({before:Int64})"
)
# Every generation of a model's space but one: its centres, then its code rows.
_DELETE_OTHER_CENTRES = (
    "/* content:generation_delete */ DELETE FROM vector_centres WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND model = {model:String} AND generation != {generation:UInt8}"
)
_DELETE_OTHER_CODES = (
    "/* content:generation_delete */ DELETE FROM vector_codes WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND model = {model:String} "
    "AND (list < {first:UInt32} OR list > {last:UInt32})"
)
# The keys under a model of the namespace's live versions' vectors that have no code row in
# one generation, an anti-join of `vectors` on the code rows, each with its version's access
# group: what a restore's re-list and a move's coverage check code. One scan with the
# default read settings, which reads the key columns of the namespace's partition of
# `vectors` once and no vector; a key a retried insert stored twice comes once.
_UNCODED = (
    "/* content:uncoded_vectors */ SELECT x.doc_key, x.content_version, x.chunk, "
    "l.access_group FROM vectors AS x "
    "INNER JOIN (SELECT doc_key, content_version, "
    "argMax(access_group, head_version) AS access_group FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY doc_key, content_version "
    "HAVING argMax(state, head_version) = 'live') AS l "
    "ON x.doc_key = l.doc_key AND x.content_version = l.content_version "
    "LEFT ANTI JOIN (SELECT DISTINCT doc_key, content_version, chunk FROM vector_codes "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String} "
    "AND list >= {first:UInt32} AND list <= {last:UInt32}) AS c "
    "ON x.doc_key = c.doc_key AND x.content_version = c.content_version AND x.chunk = c.chunk "
    "WHERE x.org_id = {org_id:UInt64} AND x.ns_id = {ns_id:UInt64} AND x.model = {model:String} "
    "LIMIT 1 BY x.content_version, x.doc_key, x.chunk"
)
# The scan runs as long as it takes: its keys go to a spool as fast as they come.
_UNCODED_SETTINGS: Final = {"max_execution_time": 0}
_UNCODED_KEY: Final = np.dtype(
    [("doc_key", "V16"), ("content_version", "<u8"), ("chunk", "<u4"), ("access_group", "V16")]
)
# The vectors of a page of uncoded keys, read by key: the keys go as the external table
# `wanted`, each with its place in the page (`at`), and `vectors`' primary key index reads
# their set. A key whose vector is gone, or of another width, comes back with no row. A
# background read, with the default read settings, as a code page's.
_UNCODED_PAGE = (
    "/* content:uncoded_page */ SELECT w.at, CAST(x.vector AS Array(Float32)) AS vec "
    "FROM (SELECT content_version, doc_key, chunk, vector FROM vectors "
    "WHERE (content_version, doc_key, chunk) IN (SELECT content_version, doc_key, chunk "
    "FROM wanted) AND org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model = {model:String} AND length(vector) = {dim:UInt32} "
    "LIMIT 1 BY content_version, doc_key, chunk) AS x "
    "INNER JOIN wanted AS w ON x.content_version = w.content_version "
    "AND x.doc_key = w.doc_key AND x.chunk = w.chunk"
)
_UNCODED_PAGE_ROW: Final = (("at", "<u4"), ("vec", ch_stream.VECTOR))
# A page's `wanted` rows, sent as RowBinary.
_UNCODED_WANTED: Final = np.dtype(
    [("at", "<u4"), ("content_version", "<u8"), ("doc_key", "V16"), ("chunk", "<u4")]
)
_UNCODED_WANTED_COLUMNS: Final = [
    "at UInt32",
    "content_version UInt64",
    "doc_key FixedString(16)",
    "chunk UInt32",
]


def _key(org_id: int, ns_id: int) -> dict[str, Any]:
    return {"org_id": org_id, "ns_id": ns_id}


def generation_range(generation: int) -> tuple[int, int]:
    """The first and last list ids of `generation`."""
    first = generation << GENERATION_SHIFT
    return first, first + LISTS_PER_GENERATION - 1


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
        Generation(
            str(r["model"]),
            int(r["generation"]),
            bool(r["complete"]),
            r["newest"],
            int(r["rows"]),
            int(r["lists"]),
            r["completed"],
        )
        for r in rows
    ]


async def centres(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    generation: int,
    *,
    level: int = FINE,
) -> Centres:
    """Generation `generation`'s centres at `level`, the fine ones by default, under
    `model`, the newest row of each list."""
    rows = await client.query_all(
        _CENTRES,
        {**_key(org_id, ns_id), "model": model, "generation": generation, "level": level},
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


# -- training ---------------------------------------------------------------------------------


def _ms(ins_ms: int) -> datetime:
    """A `DateTime64(3)` read as milliseconds since the epoch, as an aware UTC time, which
    the driver writes back unchanged."""
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(ins_ms))


async def slice_rows(
    client: ch.ContentShardClient, org_id: int, ns_id: int
) -> dict[tuple[str, int], int]:
    """The namespace's code rows on the shard by (model, generation): a scan of its code
    rows' key columns, which a training check runs at most every
    `content_training_check_seconds`."""
    rows = await client.query_all(_SLICE_ROWS, {**_key(org_id, ns_id), "shift": GENERATION_SHIFT})
    return {(str(r["model"]), int(r["generation"])): int(r["n"]) for r in rows}


@dataclass(frozen=True)
class Mark:
    """A slice's `pass_marks` row of one pass as read."""

    pass_: str
    watermark: datetime
    probes: int
    cleared: bool
    nonce: UUID
    ins_time: datetime


async def marks(
    client: ch.ContentShardClient, org_id: int, ns_id: int, passes: Sequence[str]
) -> dict[str, Mark]:
    """The slice's marks of `passes`, by pass: a read by `pass_marks`' key, with the
    keyed-read settings."""
    rows = await client.query_all(
        _MARKS, {**_key(org_id, ns_id), "passes": list(passes)}, settings=ch.SHARD_KEYED_READ
    )
    return {
        str(r["pass"]): Mark(
            str(r["pass"]),
            r["watermark"],
            int(r["probes"]),
            bool(r["cleared"]),
            UUID(str(r["nonce"])),
            r["ins_time"],
        )
        for r in rows
    }


def mark_row(
    org_id: int,
    ns_id: int,
    names: Mapping[str, str],
    pass_: str,
    *,
    watermark: datetime | None = None,
    nonce: UUID | None = None,
    probes: int = 0,
    cleared: bool = False,
    ins_time: datetime | None = None,
) -> dict[str, Any]:
    """A `pass_marks` row of the slice, with its `org` and `namespace` (`names`). With no
    `ins_time` the server sets it; a clear sends the cleared mark's, so a mark written
    since, which is newer, stays."""
    row: dict[str, Any] = {
        **_key(org_id, ns_id),
        **names,
        "pass": pass_,
        "probes": probes,
        "cleared": int(cleared),
    }
    if watermark is not None:
        row["watermark"] = _aware(watermark)
    if nonce is not None:
        row["nonce"] = nonce
    if ins_time is not None:
        row["ins_time"] = _aware(ins_time)
    return row


def _aware(at: datetime) -> datetime:
    """`at` as an aware UTC time: the driver reads a `DateTime64` as a naive UTC wall time,
    and writes a naive one as the process's local time."""
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


async def width(client: ch.ContentShardClient, org_id: int, ns_id: int, model: str) -> int | None:
    """The width of the namespace's vectors under `model` on the shard, None for none."""
    row = await client.query_one(_WIDTH, {**_key(org_id, ns_id), "model": model})
    return None if row is None else int(row["dim"])


async def sample(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    *,
    dim: int,
    rows: int,
    of: int,
    seed: int,
) -> np.ndarray:
    """Up to `rows` of the namespace's `of` or so vectors under `model`, picked by their
    key's hash under `seed`, as int8 rows read straight off the response."""
    out = np.empty((rows, dim), dtype=np.int8)
    n = 0
    params = {
        **_key(org_id, ns_id),
        "model": model,
        "dim": dim,
        "seed": seed,
        "of": max(of, rows, 1),
        "take": rows,
    }
    layout = ch_stream.vector_layout((("vec", ch_stream.VECTOR),), dim)
    async for got in ch_stream.fixed_rows(client, _SAMPLE, params, layout):
        take = min(len(got), rows - n)
        out[n : n + take] = got["vec"][:take]
        n += take
    return out[:n]


@dataclass(frozen=True)
class CodePage:
    """A page of a generation's code rows, with their int8 vectors: `found` is false for a
    row whose vector is gone, whose values are zero."""

    lists: np.ndarray  # uint32
    doc_keys: list[bytes]
    versions: np.ndarray  # uint64
    chunks: np.ndarray  # uint32
    groups: np.ndarray  # uint32
    ins_ms: np.ndarray  # int64, each row's `ins_time` in milliseconds
    found: np.ndarray  # bool
    values: np.ndarray  # int8, one row a code row

    def last(self) -> tuple[int, bytes, int, int]:
        """The key after which the next page starts."""
        return (
            int(self.lists[-1]),
            self.doc_keys[-1],
            int(self.versions[-1]),
            int(self.chunks[-1]),
        )


async def code_page(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    generation: int,
    *,
    dim: int,
    rows: int,
    after: tuple[int, bytes, int, int] | None,
) -> CodePage | None:
    """Up to `rows` of `generation`'s code rows under `model` past the key `after` (None:
    from its first), the newest row of each key, with their int8 vectors; None past the
    last. Default read settings: a background scan."""
    first, last = generation_range(generation)
    params: dict[str, Any] = {
        **_key(org_id, ns_id),
        "model": model,
        "first": first,
        "last": last,
        "dim": dim,
        "rows": rows,
    }
    at_list, at_doc, at_version, at_chunk = after or (0, bytes(16), 0, 0)
    params.update(
        from_start=after is None,
        at_list=at_list,
        at_doc=at_doc,
        at_version=at_version,
        at_chunk=at_chunk,
    )
    layout = ch_stream.vector_layout(_CODE_PAGE_ROW, dim)
    parts = [got async for got in ch_stream.fixed_rows(client, _CODE_PAGE, params, layout)]
    if not parts or not sum(len(p) for p in parts):
        return None
    got = np.concatenate(parts)
    return CodePage(
        got["list"].astype(np.uint32),
        [bytes(k) for k in got["doc_key"]],
        got["content_version"].astype(np.uint64),
        got["chunk"].astype(np.uint32),
        got["group_index"].astype(np.uint32),
        got["ins_ms"].astype(np.int64),
        got["found"].astype(bool),
        got["vec"].astype(np.int8),
    )


async def held_codes(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    keys: Sequence[tuple[int, bytes, int, int]],
) -> dict[tuple[int, bytes, int, int], int]:
    """Of `keys` (list, doc_key, content_version, chunk), those a code row holds, each with
    its newest `ins_time` in milliseconds: one read by `vector_codes`' key, the keys sent as
    an external table."""
    if not keys:
        return {}
    data = "\n".join(
        json.dumps(
            {"list": k[0], "doc_key_hex": k[1].hex(), "content_version": k[2], "chunk": k[3]}
        )
        for k in keys
    )
    rows = await client.query_all(
        _HELD_KEYS,
        {**_key(org_id, ns_id), "model": model},
        external_data=ExternalData(
            file_name="wanted", data=data.encode(), fmt="JSONEachRow", structure=_WANTED
        ),
    )
    return {
        (
            int(r["list"]),
            bytes.fromhex(str(r["doc_key_hex"])),
            int(r["content_version"]),
            int(r["chunk"]),
        ): int(r["ins_ms"])
        for r in rows
    }


def relisted_row(
    org_id: int, ns_id: int, model: str, page: CodePage, at: int, *, list_: int
) -> dict[str, Any]:
    """Row `at` of `page` coded into `list_`, with its access-group index and its `ins_time`:
    a narrowing or widening written since, whose `ins_time` is later, wins over it."""
    vector = ChunkVector(
        page.doc_keys[at], int(page.versions[at]), int(page.chunks[at]), model, page.values[at]
    )
    row = code_row(org_id, ns_id, vector, list_=list_, group_index=int(page.groups[at]))
    return {**row, "ins_time": _ms(int(page.ins_ms[at]))}


def centre_row(
    org_id: int,
    ns_id: int,
    model: str,
    generation: int,
    level: int,
    list_: int,
    centre: Sequence[int],
    scale: float,
    rows: int,
    *,
    parent: int = 0,
) -> dict[str, Any]:
    """A `vector_centres` row: a fine centre with its coarse list (`parent`), or a coarse
    one, with the rows its list held."""
    return {
        **_key(org_id, ns_id),
        "model": model,
        "generation": generation,
        "level": level,
        "list": list_,
        "centre": list(centre),
        "scale": scale,
        "rows": rows,
        "parent": parent,
        "complete": 0,
    }


def complete_row(
    org_id: int, ns_id: int, model: str, generation: int, lists: int, rows: int
) -> dict[str, Any]:
    """The row that marks `generation` complete, with the lists it holds and the rows it
    was trained on, which the next training check compares."""
    return {
        **centre_row(org_id, ns_id, model, generation, COMPLETE, lists, [], 0.0, rows),
        "complete": 1,
    }


@dataclass(frozen=True)
class Layout:
    """A generation's centres as a recompute replaces them: its fine lists with each one's
    coarse list, its coarse lists, and the centres' width."""

    fine: np.ndarray  # uint32, ascending
    parents: np.ndarray  # uint32, each fine list's coarse list
    coarse: np.ndarray  # uint32, ascending
    dim: int


async def layout(
    client: ch.ContentShardClient, org_id: int, ns_id: int, model: str, generation: int
) -> Layout:
    rows = await client.query_all(
        _LAYOUT,
        {
            **_key(org_id, ns_id),
            "model": model,
            "generation": generation,
            "levels": [FINE, COARSE],
        },
    )
    fine = [r for r in rows if int(r["level"]) == FINE]
    coarse = [r for r in rows if int(r["level"]) == COARSE]
    return Layout(
        np.asarray([int(r["list"]) for r in fine], dtype=np.uint32),
        np.asarray([int(r["parent"]) for r in fine], dtype=np.uint32),
        np.asarray([int(r["list"]) for r in coarse], dtype=np.uint32),
        max((int(r["dim"]) for r in rows), default=0),
    )


async def replace_centres(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    generation: int,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """Insert a recompute's centre rows of `generation`, all in one insert, then delete the
    rows they replace, those of an earlier `ins_time`: a read between the two takes the
    newer row of each list, and a writer loads the generation's centres again once its
    newest `ins_time` moves. The deletion is the housekeeping path
    `knowledge.centre_recompute`."""
    await client.insert("vector_centres", [dict(r) for r in rows])
    params = {**_key(org_id, ns_id), "model": model, "generation": generation}
    newest = await client.query_one(_NEWEST_CENTRE, params)
    if newest is None:
        return
    with governance_journal.not_journalled("knowledge.centre_recompute"):
        await client.execute(_DELETE_REPLACED, {**params, "before": int(newest["ins_ms"])})


async def delete_centres_but(
    client: ch.ContentShardClient, org_id: int, ns_id: int, model: str, generation: int
) -> None:
    """Delete the centres of every generation of `model`'s space but `generation`: a
    training's housekeeping path `knowledge.vector_training`."""
    params = {**_key(org_id, ns_id), "model": model, "generation": generation}
    with governance_journal.not_journalled("knowledge.vector_training"):
        await client.execute(_DELETE_OTHER_CENTRES, params)


async def delete_codes_but(
    client: ch.ContentShardClient, org_id: int, ns_id: int, model: str, generation: int
) -> None:
    """Delete the code rows of every generation of `model`'s space but `generation`."""
    first, last = generation_range(generation)
    params = {**_key(org_id, ns_id), "model": model, "first": first, "last": last}
    with governance_journal.not_journalled("knowledge.vector_training"):
        await client.execute(_DELETE_OTHER_CODES, params)


@dataclass(frozen=True)
class Uncoded:
    """A page of live versions' vectors with no code row in a generation, with each one's
    version's access group."""

    doc_keys: list[bytes]
    versions: np.ndarray  # uint64
    chunks: np.ndarray  # uint32
    groups: list[bytes]
    values: np.ndarray  # int8


async def _uncoded_page(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    dim: int,
    keys: np.ndarray,
) -> Uncoded:
    """The vectors of `keys` (`_UNCODED_KEY` rows), read by key with the keys sent as an
    external table; a key whose vector is gone, or of another width, is left out."""
    wanted = np.zeros(len(keys), dtype=_UNCODED_WANTED)
    wanted["at"] = np.arange(len(keys))
    for name in ("content_version", "doc_key", "chunk"):
        wanted[name] = keys[name]
    table = ExternalData(
        file_name="wanted",
        data=wanted.tobytes(),
        fmt="RowBinary",
        structure=_UNCODED_WANTED_COLUMNS,
    )
    params = {**_key(org_id, ns_id), "model": model, "dim": dim}
    layout = ch_stream.vector_layout(_UNCODED_PAGE_ROW, dim)
    parts = [
        got
        async for got in ch_stream.fixed_rows(
            client, _UNCODED_PAGE, params, layout, external_data=table
        )
    ]
    got = np.concatenate(parts) if parts else np.zeros(0, dtype=layout)
    kept = keys[got["at"]]
    return Uncoded(
        [bytes(k) for k in kept["doc_key"]],
        kept["content_version"].astype(np.uint64),
        kept["chunk"].astype(np.uint32),
        [bytes(g) for g in kept["access_group"]],
        got["vec"].astype(np.int8),
    )


async def uncoded(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    generation: int,
    *,
    dim: int,
    rows: int,
) -> AsyncGenerator[Uncoded, None]:
    """The vectors under `model` of the namespace's live versions with no code row in
    `generation`, `rows` keys at a time. The keys come off one anti-join, written to a
    temporary file as fast as the response sends them, so its scan runs once and never
    waits on the caller's coding; each page's vectors are then read by its keys
    (`_uncoded_page`). A page whose vectors are all gone is skipped."""
    first, last = generation_range(generation)
    params = {**_key(org_id, ns_id), "model": model, "first": first, "last": last}
    with tempfile.TemporaryFile() as spool:
        async for got in ch_stream.fixed_rows(
            client, _UNCODED, params, _UNCODED_KEY, settings=_UNCODED_SETTINGS
        ):
            got.tofile(spool)
        spool.seek(0)
        while len(keys := np.fromfile(spool, dtype=_UNCODED_KEY, count=rows)):
            page = await _uncoded_page(client, org_id, ns_id, model, dim, keys)
            if page.doc_keys:
                yield page


# -- the vector leg ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LegQuery:
    """A query under one model: its vector at the model's width, which centres and vectors
    of record are scored against, and its 4-bit words, which codes are."""

    vector: np.ndarray  # float32
    words: QueryWords


def leg_query(vector: Sequence[float] | np.ndarray) -> LegQuery:
    q = np.asarray(vector, dtype=np.float32)
    return LegQuery(q, query_levels(q))


@dataclass(frozen=True)
class LegStatement:
    """A rescoring statement: its text, its values, and the settings sent beside the text
    (`_each_model_alone`)."""

    sql: str
    params: dict[str, Any]
    settings: dict[str, Any]


def _by_model(models: Sequence[str], expr: Callable[[int], str]) -> str:
    """`expr(i)` of the row's model, the `i`th of `models` (bound as `m<i>`). A statement
    that scores more than one model runs with `_each_model_alone(models)`."""
    if len(models) == 1:
        return expr(0)
    arms = ", ".join(f"model = {{m{i}:String}}, {expr(i)}" for i in range(len(models)))
    return f"multiIf({arms}, 0)"


def _each_model_alone(models: Sequence[str]) -> dict[str, Any]:
    """The settings of a statement that scores `models`. With two or more, each model's arm
    of `_by_model` runs on that model's rows alone: ClickHouse otherwise computes every arm
    on every row, and a model's query vector and words are as wide as its own vectors and
    codes, so another model's row fails its arm. They are sent beside the statement's text,
    never in it: a `SETTINGS` clause in a subquery or a `WITH` item does not reach its
    expressions, so a statement that composes this one sends them for the whole."""
    if len(models) == 1:
        return {}
    return {"short_circuit_function_evaluation": "force_enable"}


def _code_score(i: int) -> str:
    """The code score of a row's `code` against model `i`'s query words: Σ_j 2^j
    (popcount(code ∧ pos_j) − popcount(code ∧ neg_j)), as `content_vectors.code_scores`."""
    bits = range(QUERY_BITS)
    terms = " + ".join(
        f"{1 << j} * (bitCount(bitAnd(c, p{j})) - bitCount(bitAnd(c, n{j})))" for j in bits
    )
    names = ", ".join(f"p{j}, n{j}" for j in bits)
    words = ", ".join(f"{{{s}{j}_{i}:Array(UInt64)}}" for j in bits for s in ("p", "n"))
    return f"arraySum(arrayMap((c, {names}) -> {terms}, code, {words}))"


def _query_params(models: Sequence[str], queries: Mapping[str, LegQuery]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for i, model in enumerate(models):
        q = queries[model]
        params[f"m{i}"] = model
        params[f"q{i}"] = [float(x) for x in q.vector]
        for j in range(QUERY_BITS):
            params[f"p{j}_{i}"] = list(q.words.pos[j])
            params[f"n{j}_{i}"] = list(q.words.neg[j])
    return params


def _readers(
    params: dict[str, Any], scope: AccessScope, ns_ids: Sequence[int], shown: Collection[UUID]
) -> str:
    """Where an `access_principal_groups` row is one the caller reads by: a row of its
    principals under source 0, or under a source of `shown` for its fetch-only groups, or
    principal 0's row in an ordinary namespace of `ns_ids`. Values bound in `params`."""
    principal, bound = ch_params.one_of(
        "principal", sorted(scope.principals), "rp", of="FixedString(16)"
    )
    params.update(
        bound,
        r_wide=PRINCIPAL_NAMESPACE,
        r_nil=NIL_SOURCE,
        r_shown=sorted(shown),
        r_ordinary=sorted(scope.ordinary & set(ns_ids)),
    )
    return (
        f"(({principal} AND (source = {{r_nil:UUID}} OR source IN {{r_shown:Array(UUID)}})) "
        "OR (principal = {r_wide:FixedString(16)} AND ns_id IN {r_ordinary:Array(UInt64)}))"
    )


def readable_sql(
    params: dict[str, Any],
    scope: AccessScope,
    ns_ids: Sequence[int],
    *,
    shown: Collection[UUID] = (),
) -> list[str]:
    """One `WITH` item a namespace, `(…) AS _r<i>` for the `i`th of `ns_ids`: the caller's
    readable group indexes in it as a bitmap, the OR of the rows it reads by (`_readers`)
    less (`bitmapAndnot`) the `ALL` rows of the sources the request withholds there. A
    namespace with no row reads nothing. Values bound in `params`."""
    readers = _readers(params, scope, ns_ids, shown)
    params["r_all"] = PRINCIPAL_ALL
    items = []
    for i, ns in enumerate(ns_ids):
        params[f"rn{i}"] = ns
        bitmap = "groupBitmapMergeStateIf(groups, principal != {r_all:FixedString(16)})"
        rows = readers
        withheld = sorted(scope.withheld_sources(ns))
        if withheld:
            params[f"rw{i}"] = withheld
            gone = f"principal = {{r_all:FixedString(16)}} AND source IN {{rw{i}:Array(UUID)}}"
            bitmap = f"bitmapAndnot({bitmap}, groupBitmapMergeStateIf(groups, {gone}))"
            rows = f"({readers} OR ({gone}))"
        items.append(
            f"(SELECT {bitmap} FROM access_principal_groups WHERE org_id = {{org_id:UInt64}} "
            f"AND ns_id = {{rn{i}:UInt64}} AND {rows}) AS _r{i}"
        )
    return items


def readable_term(ns_ids: Sequence[int], among: Collection[int] | None = None) -> str:
    """A row passes when its namespace's bitmap holds its group index: the bitmaps of
    `ns_ids`, `_r<i>` in that order, or of those in `among` alone, for a statement that
    reads only the namespaces of `among`."""
    at = [i for i, ns in enumerate(ns_ids) if among is None or ns in among]
    if len(at) == 1:
        return f"bitmapContains(_r{at[0]}, group_index)"
    arms = ", ".join(f"ns_id = {{rn{i}:UInt64}}, bitmapContains(_r{i}, group_index)" for i in at)
    return f"multiIf({arms}, 0)"


def owned_term(params: dict[str, Any], owned: Mapping[int, tuple[int, int]], key8: str) -> str:
    """' AND' the term that keeps a row of a namespace of `owned` only when its document's
    key, whose first 8 bytes `key8` reads, is in the range the shard owns of it
    (`content_directory.owned_keys`); '' for none. Values bound in `params`."""
    if not owned:
        return ""
    ns = sorted(owned)
    params.update(own_ns=ns, own_lo=[owned[n][0] for n in ns], own_hi=[owned[n][1] for n in ns])
    at = "transform(ns_id, {own_ns:Array(UInt64)}, {own_%s:Array(UInt64)}, toUInt64(0))"
    return (
        f" AND (NOT has({{own_ns:Array(UInt64)}}, ns_id) OR {key8} BETWEEN {at % 'lo'} "
        f"AND {at % 'hi'})"
    )


# The newest complete generation of each slice's serving model: of two, the one fewer than
# 128 steps ahead (`vector_lists.newer`).
_GENS = (
    "gens AS (SELECT ns_id, model, "
    "arrayFirst(g -> arrayAll(o -> (toInt16(g) - o + 256) % 256 < 128, gs), gs) AS generation "
    "FROM (SELECT ns_id, model, groupUniqArray(generation) AS gs FROM vector_centres "
    "WHERE org_id = {org_id:UInt64} AND (ns_id, model) IN {slices:Array(Tuple(UInt64, String))} "
    "AND complete = 1 GROUP BY ns_id, model))"
)


def _centres(level: int, score: str, where: str) -> str:
    """The newest row of each centre at `level` of the IVF slices' newest complete
    generations, with its `score` against the query and its rank in its slice: a recompute
    inserts a centre's new row before it deletes the old one."""
    return (
        f"SELECT ns_id, model, list, row_number() OVER (PARTITION BY ns_id, model "
        f"ORDER BY {score} DESC, list) AS rank FROM (SELECT ns_id, model, list, "
        "argMax(centre, ins_time) AS centre, argMax(scale, ins_time) AS scale "
        "FROM vector_centres WHERE org_id = {org_id:UInt64} "
        "AND (ns_id, model, generation) IN (SELECT ns_id, model, generation FROM gens "
        "WHERE (ns_id, model) IN {ivf:Array(Tuple(UInt64, String))}) "
        f"AND level = {level} AND complete = 0{where} GROUP BY ns_id, model, list)"
    )


@dataclass(frozen=True)
class LegParts:
    """The vector leg as a statement composes it: its `WITH` items (`gens`, and `coarse`
    and `probed` when a slice probes), its code scan, the parameters both bind, and the
    settings the composing statement runs with (`_each_model_alone`), sent beside its
    text."""

    items: list[str]
    scan: str
    params: dict[str, Any]
    settings: dict[str, Any]


def _past(params: dict[str, Any], after: Candidate | None) -> str:
    """The scan's condition past `after`, in its order, '' from the start."""
    if after is None:
        return ""
    params.update(
        a_score=after.code,
        a_ns=after.ns_id,
        a_doc=after.doc_key,
        a_version=after.content_version,
        a_chunk=after.chunk,
    )
    return (
        " AND (score < {a_score:Int64} OR (score = {a_score:Int64} "
        "AND (ns_id, doc_key, content_version, chunk) > ({a_ns:UInt64}, "
        "{a_doc:FixedString(16)}, {a_version:UInt64}, {a_chunk:UInt32})))"
    )


def _scan(models: Sequence[str], table: str, lists: str, readable: Sequence[int], past: str) -> str:
    return (
        "SELECT ns_id, model, hex(doc_key) AS doc_key_hex, content_version, chunk, "
        f"{_by_model(models, _code_score)} AS score FROM {table} "
        "WHERE org_id = {org_id:UInt64} "
        "AND (ns_id, model) IN {slices:Array(Tuple(UInt64, String))} "
        f"AND ({lists}) AND {readable_term(readable)}{past} "
        "ORDER BY score DESC, ns_id, doc_key, content_version, chunk LIMIT {keep:UInt32}"
    )


def leg_parts(
    org_id: int,
    slices: Sequence[Slice],
    queries: Mapping[str, LegQuery],
    *,
    readable: Sequence[int],
    keep: int,
    coarse: int,
    after: Candidate | None = None,
    org_lists: Sequence[int] | None = None,
    owned: Mapping[int, tuple[int, int]] | None = None,
    docs: str = "",
) -> LegParts:
    """The vector leg over `slices` of one shard: each slice's code rows the caller's bitmaps
    admit, of the documents the shard owns of a namespace of `owned` (`owned_term`) and,
    with `docs`, of those a term over (ns_id, doc_key) holds for, scored against its model's
    query words, the best `keep` by code score, equal scores by key, past `after` when
    given. A slice that probes reads the code rows of its best `probes` lists, chosen from
    its newest complete generation's `coarse` best coarse lists' fine centres; one that does
    not, every code row of its newest complete generation, or of the untrained list while it
    has none. It reads `vector_codes` and `vector_centres` and no table by key. With
    `org_lists`, the org's lists a whole-org search picked, it reads those lists of
    `vector_codes_org` instead, every slice under the one model of the org's set: the same
    scan, access test and order. The bitmaps are the composing statement's (`readable_sql`),
    one a namespace of `readable`, in that order."""
    ns_ids = [s.ns_id for s in slices]
    if len(set(ns_ids)) < len(ns_ids):
        raise ValueError("a search reads a namespace under its serving model alone")
    models = sorted({s.model for s in slices})
    params: dict[str, Any] = {
        **_query_params(models, queries),
        "org_id": org_id,
        "slices": [(s.ns_id, s.model) for s in slices],
        "keep": keep,
    }
    past = _past(params, after) + owned_term(params, owned or {}, _DOC_KEY8)
    if docs:
        past += f" AND {docs}"
    if org_lists is not None:
        if len(models) != 1:
            raise ValueError("an org's lists hold one model")
        params["org_lists"] = sorted(org_lists)
        scan = _scan(
            models, "vector_codes_org", "list IN {org_lists:Array(UInt32)}", readable, past
        )
        return LegParts([], scan, params, {})
    ivf = [s for s in slices if s.probes]
    items = [_GENS]
    # Every code row of one generation: the newest complete one of a slice that does not
    # probe, or the untrained list of a slice with none.
    lists = [
        "(ns_id, model, bitShiftRight(list, {shift:UInt8})) IN (SELECT ns_id, model, generation "
        "FROM gens WHERE (ns_id, model) NOT IN {ivf:Array(Tuple(UInt64, String))})",
        "((ns_id, model) NOT IN (SELECT ns_id, model FROM gens) AND list = {untrained:UInt32})",
    ]
    params.update(ivf=[(s.ns_id, s.model) for s in ivf], shift=GENERATION_SHIFT)
    params["untrained"] = UNTRAINED_LIST
    if ivf:
        centre = _by_model(models, lambda i: f"dotProduct(centre, {{q{i}:Array(Float32)}}) * scale")
        params.update(coarse=coarse, ivf_ns=[s.ns_id for s in ivf], ivf_p=[s.probes for s in ivf])
        items.append(
            f"coarse AS (SELECT ns_id, model, list FROM ({_centres(COARSE, centre, '')}) "
            "WHERE rank <= {coarse:UInt32})"
        )
        parent = " AND (ns_id, model, parent) IN (SELECT ns_id, model, list FROM coarse)"
        items.append(
            f"probed AS (SELECT ns_id, model, list FROM ({_centres(FINE, centre, parent)}) "
            "WHERE rank <= transform(ns_id, {ivf_ns:Array(UInt64)}, {ivf_p:Array(UInt64)}, "
            "toUInt64(0)))"
        )
        lists.insert(0, "(ns_id, model, list) IN (SELECT ns_id, model, list FROM probed)")
    scan = _scan(models, "vector_codes", " OR ".join(lists), readable, past)
    return LegParts(items, scan, params, _each_model_alone(models))


def exact_parts(
    org_id: int, slices: Sequence[Slice], queries: Mapping[str, LegQuery], keys: str, *, keep: int
) -> LegStatement:
    """The vector leg over a search filter's few passing documents of one shard, `keys` the
    term over their (ns_id, doc_key, content_version), their versions bound as
    `xk_versions`: every chunk's `vectors` row under its slice's model, read by key and
    scored as rescoring scores it (`rescore_sql`), the best `keep`, equal scores by key.
    The documents passed the caller's access on their heads, so no bitmap is read."""
    models = sorted({s.model for s in slices})
    params: dict[str, Any] = {
        "org_id": org_id,
        "xv_ns": [s.ns_id for s in slices],
        "xv_models": [s.model for s in slices],
        "xv_keep": keep,
    }
    for i, model in enumerate(models):
        params[f"m{i}"] = model
        params[f"q{i}"] = [float(x) for x in queries[model].vector]
    dot = _by_model(models, lambda i: f"dotProduct(vector, {{q{i}:Array(Float32)}})")
    sql = (
        "SELECT ns_id, model, hex(doc_key) AS doc_key_hex, content_version, chunk, "
        f"{dot} * scale AS score, hidden, hidden_passage FROM vectors "
        "WHERE content_version IN {xk_versions:Array(UInt64)} AND org_id = {org_id:UInt64} "
        f"AND {keys} AND model = transform(ns_id, {{xv_ns:Array(UInt64)}}, "
        "{xv_models:Array(String)}, '') "
        "ORDER BY score DESC, ns_id, doc_key, content_version, chunk "
        "LIMIT 1 BY content_version, ns_id, doc_key, chunk LIMIT {xv_keep:UInt32}"
    )
    return LegStatement(sql, params, _each_model_alone(models))


def _counted(readers: str) -> str:
    """Each namespace of `ns`'s bitmap counts: of its code rows (`rows`) and of those of the
    groups the caller reads by (`readable`, `readers`), from `access_principal_groups` by
    key."""
    return (
        "SELECT ns_id, sumIf(row_count, principal = {r_all:FixedString(16)}) AS rows, "
        "sumIf(row_count, principal != {r_all:FixedString(16)}) AS readable "
        "FROM access_principal_groups WHERE org_id = {org_id:UInt64} "
        "AND ns_id IN {ns:Array(UInt64)} "
        f"AND ({readers} OR principal = {{r_all:FixedString(16)}}) GROUP BY ns_id"
    )


def counts_sql(
    params: dict[str, Any], scope: AccessScope, ns_ids: Sequence[int], shown: Collection[UUID]
) -> str:
    """The bitmaps' counts of each of `ns_ids` for the caller of `scope` (`_counted`), as a
    statement that holds the namespaces as `ns` composes them. Values bound in `params`."""
    params.update(r_all=PRINCIPAL_ALL, ns=list(ns_ids))
    return _counted(_readers(params, scope, ns_ids, shown))


def _slices_sql(readers: str) -> str:
    """What each slice's probes are planned by: the lists of its serving model's complete
    generations, the probes the recall check raised it to under that model, and the bitmaps'
    counts of its code rows and of those of the groups the caller reads by (`readers`); and
    its `metering` count of chunks without a vector under that model, which a search's
    coverage names. `pass_marks`, `access_principal_groups` and `metering` are read by
    key."""
    return (
        "/* content:vector_slices */ SELECT n.ns_id AS ns_id, c.gens AS gens, "
        "m.probes AS probes, m.cleared AS cleared, b.rows AS rows, b.readable AS readable, "
        "u.unembedded AS unembedded "
        "FROM (SELECT arrayJoin({ns:Array(UInt64)}) AS ns_id) AS n "
        "LEFT JOIN (SELECT ns_id, groupArray((generation, list)) AS gens FROM vector_centres "
        "WHERE org_id = {org_id:UInt64} "
        "AND (ns_id, model) IN {slices:Array(Tuple(UInt64, String))} "
        "AND complete = 1 GROUP BY ns_id) AS c ON n.ns_id = c.ns_id "
        "LEFT JOIN (SELECT ns_id, probes, cleared FROM pass_marks FINAL "
        "WHERE org_id = {org_id:UInt64} "
        "AND (ns_id, pass) IN {marks:Array(Tuple(UInt64, String))}) AS m ON n.ns_id = m.ns_id "
        f"LEFT JOIN ({_counted(readers)}) AS b ON n.ns_id = b.ns_id "
        "LEFT JOIN (SELECT ns_id, sum(value) AS unembedded FROM metering "
        "WHERE org_id = {org_id:UInt64} AND hour = {count_hour:DateTime('UTC')} "
        "AND (ns_id, metric) IN {unembedded:Array(Tuple(UInt64, String))} "
        "GROUP BY ns_id) AS u ON n.ns_id = u.ns_id"
    )


async def slice_stats(
    client: ch.ContentShardClient,
    org_id: int,
    models: Mapping[int, str],
    scope: AccessScope,
    *,
    shown: Collection[UUID] = (),
) -> dict[int, SliceStats]:
    """What each namespace's slice on the shard is planned by, under its serving model
    (`models`, by ns_id), for the caller of `scope`: one statement, reading the marks and
    the bitmaps by key."""
    ns_ids = sorted(models)
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns": ns_ids,
        "slices": [(ns, models[ns]) for ns in ns_ids],
        "marks": [(ns, probes_pass(models[ns])) for ns in ns_ids],
        "unembedded": [(ns, unembedded_metric(models[ns])) for ns in ns_ids],
        "count_hour": content_metering.COUNT_HOUR,
        "r_all": PRINCIPAL_ALL,
    }
    sql = _slices_sql(_readers(params, scope, ns_ids, shown))
    rows = await client.query_all(sql, params, settings=ch.SHARD_KEYED_READ)
    out = {}
    for r in rows:
        ns = int(r["ns_id"])
        raised = 0 if r["cleared"] else int(r["probes"] or 0)
        out[ns] = SliceStats(
            ns,
            models[ns],
            newest_lists((int(g), int(n)) for g, n in r["gens"] or ()),
            int(r["rows"] or 0),
            int(r["readable"] or 0),
            raised,
            max(0, int(r["unembedded"] or 0)),
        )
    return out


def rescore_sql(
    org_id: int, candidates: Sequence[Candidate], queries: Mapping[str, LegQuery]
) -> LegStatement:
    """The rescoring of `candidates` of one shard: each one's `vectors` row under its model,
    read by key, content version first, as `vectors`' key leads, with the query's dot
    product with its int8 values times its scale, its `hidden` flag and passage. Its
    settings go beside the keyed-read ones."""
    models = sorted({c.model for c in candidates})
    keys = sorted({(c.content_version, c.ns_id, c.doc_key, c.chunk, c.model) for c in candidates})
    term, bound = ch_params.one_of(
        "(content_version, ns_id, doc_key, chunk, model)",
        keys,
        "rk",
        of="Tuple(UInt64, UInt64, FixedString(16), UInt32, String)",
    )
    params = {
        **_query_params(models, queries),
        **bound,
        "org_id": org_id,
        "versions": sorted({k[0] for k in keys}),
    }
    dot = _by_model(models, lambda i: f"dotProduct(vector, {{q{i}:Array(Float32)}})")
    sql = (
        "/* content:vector_rescore */ SELECT ns_id, model, hex(doc_key) AS doc_key_hex, "
        f"content_version, chunk, {dot} * scale AS score, hidden, hidden_passage FROM vectors "
        "WHERE content_version IN {versions:Array(UInt64)} AND org_id = {org_id:UInt64} "
        f"AND {term} LIMIT 1 BY content_version, ns_id, doc_key, chunk, model"
    )
    return LegStatement(sql, params, _each_model_alone(models))


async def rescore(
    client: ch.ContentShardClient,
    org_id: int,
    candidates: Sequence[Candidate],
    queries: Mapping[str, LegQuery],
    *,
    query_id: str = "",
) -> list[Rescored]:
    """Rescore `candidates` of one shard in one statement by key, with the keyed-read
    settings, under `query_id` when given; its text carries the query, so the query log
    keeps none of it. A candidate whose vector is gone, its version erased, has no
    answer."""
    if not candidates:
        return []
    statement = rescore_sql(org_id, candidates, queries)
    settings = {**ch.SHARD_KEYED_READ, **statement.settings, **LOG_TEXT_CUT}
    if query_id:
        settings["query_id"] = query_id
    rows = await client.query_all(statement.sql, statement.params, settings=settings)
    by_key = {(c.ns_id, c.model, c.doc_key, c.content_version, c.chunk): c for c in candidates}
    out = []
    for r in rows:
        key = (
            int(r["ns_id"]),
            str(r["model"]),
            bytes.fromhex(str(r["doc_key_hex"])),
            int(r["content_version"]),
            int(r["chunk"]),
        )
        out.append(
            Rescored(by_key[key], float(r["score"]), bool(r["hidden"]), int(r["hidden_passage"]))
        )
    return out


# -- the forced merge ---------------------------------------------------------------------------


def _partitions_sql(merges: str) -> str:
    """Each `vector_codes` partition of the shard: its rows, its largest part's, and whether
    a merge of it runs in `merges`, the `system.merges` of one server or of every
    replica."""
    return (
        "/* content:codes_partitions */ SELECT p.partition_id AS partition_id, "
        "p.total AS rows, p.largest AS largest, m.partition_id != '' AS merging "
        "FROM (SELECT partition_id, sum(rows) AS total, max(rows) AS largest FROM system.parts "
        "WHERE database = currentDatabase() AND table = 'vector_codes' AND active "
        f"GROUP BY partition_id) AS p LEFT JOIN (SELECT DISTINCT partition_id FROM {merges} "
        "WHERE database = currentDatabase() AND table = 'vector_codes' AND NOT is_mutation) "
        "AS m ON p.partition_id = m.partition_id ORDER BY p.partition_id"
    )


@dataclass(frozen=True)
class Partition:
    """A `vector_codes` partition: its rows, its largest part's, and whether it merges."""

    partition_id: str
    rows: int
    largest: int
    merging: bool


async def code_partitions(client: ch.ContentShardClient) -> list[Partition]:
    """Every `vector_codes` partition of the shard, from `system.parts` and the merges of
    every replica, or of the answering server where it has no `default` cluster. Any other
    failure, such as a replica that does not answer, raises: a merge it runs would go
    unseen."""
    try:
        sql = _partitions_sql("clusterAllReplicas('default', system.merges)")
        rows = await client.query_all(sql)
    except Exception as e:
        if error_code(e) != CLUSTER_DOESNT_EXIST:
            raise
        rows = await client.query_all(_partitions_sql("system.merges"))
    return [
        Partition(str(r["partition_id"]), int(r["rows"]), int(r["largest"]), bool(r["merging"]))
        for r in rows
    ]


async def merge_partition(client: ch.ContentShardClient, partition_id: str) -> None:
    """Merge `vector_codes` partition `partition_id` into one part. A partition id is the
    partition key's value, `ns_id % 64`, which a statement cannot bind: it is checked to be
    one before it is written in."""
    if not partition_id.isdigit():
        raise ValueError(f"{partition_id!r} is no vector_codes partition")
    await client.execute(
        f"/* content:codes_merge */ OPTIMIZE TABLE vector_codes PARTITION ID '{partition_id}' FINAL"
    )


# The slices of the shard whose training mark is not cleared.
_TRAINING_MARKS = (
    "/* content:training_marks */ SELECT org_id, ns_id FROM pass_marks FINAL "
    "WHERE pass = {pass:String} AND cleared = 0"
)


async def training_marks(client: ch.ContentShardClient) -> list[tuple[int, int]]:
    """(org_id, ns_id) of each slice of the shard whose training mark is not cleared."""
    rows = await client.query_all(_TRAINING_MARKS, {"pass": TRAINING})
    return [(int(r["org_id"]), int(r["ns_id"])) for r in rows]


# -- the recall check -------------------------------------------------------------------------

# A slice's recall counts in `metering`, by hour and model (`recall_metric`): its samples,
# the results of their searches' top 10 they should have held and those they held, and the
# probes they read, summed.
RECALL_SAMPLES: Final = "recall_samples"
RECALL_WANTED: Final = "recall_wanted"
RECALL_HITS: Final = "recall_hits"
RECALL_PROBES: Final = "recall_probes"
# The exact top 10 fills no filesystem cache: a block the cache holds is read from it, and
# one it misses is read from object storage and not kept.
TRUTH_READ: Final = {"read_from_filesystem_cache_if_exists_otherwise_bypass_cache": 1}


def recall_metric(kind: str, model: str) -> str:
    """The `metering` measure of a recall count `kind` under `model`: kept per model, so a
    change of model reads only its own samples."""
    return f"{kind}:{model}"


def truth_sql(
    org_id: int,
    ns_id: int,
    model: str,
    query: np.ndarray,
    scope: AccessScope,
    *,
    rows: int,
    depth: int,
    shown: Collection[UUID] = (),
) -> tuple[str, dict[str, Any]]:
    """The best `rows` of a slice's `vectors` rows under `model`, by the query's dot product
    with its int8 values times its scale, equal scores by key; of those, the best `depth`
    whose code row the caller's bitmaps admit, as the leg tests them, each chunk once, then
    the others. Each row carries how many rows were ranked. The rank is a top-N sort, which
    holds `rows` rows, and the slice's code rows stream past them, so the statement's memory
    follows `rows` and not the slice."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns_id": ns_id,
        "model": model,
        "q": [float(x) for x in query],
        "rows": rows,
        "depth": depth,
    }
    [readable] = readable_sql(params, scope, [ns_id], shown=shown)
    slice_ = "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}"
    sql = (
        "/* content:recall_truth */ SELECT hex(t.doc_key) AS doc_key_hex, "
        "t.content_version AS content_version, t.chunk AS chunk, t.score AS score, "
        "if(c.readable = 1, 1, 0) AS readable, t.ranked AS ranked FROM "
        f"(WITH {readable} SELECT doc_key, content_version, chunk, toUInt8(1) AS readable "
        f"FROM vector_codes {slice_} AND {readable_term([ns_id])}) AS c "
        "RIGHT JOIN (SELECT doc_key, content_version, chunk, score, count() OVER () AS ranked "
        "FROM (SELECT doc_key, content_version, chunk, "
        f"dotProduct(vector, {{q:Array(Float32)}}) * scale AS score FROM vectors {slice_} "
        "ORDER BY score DESC, doc_key, content_version, chunk LIMIT {rows:UInt32})) AS t "
        "ON c.doc_key = t.doc_key AND c.content_version = t.content_version "
        "AND c.chunk = t.chunk "
        "ORDER BY readable DESC, score DESC, t.doc_key, t.content_version, t.chunk "
        "LIMIT 1 BY t.doc_key, t.content_version, t.chunk LIMIT {depth:UInt32}"
    )
    return sql, params


async def truth(
    client: ch.ContentShardClient,
    sql: str,
    params: Mapping[str, Any],
    *,
    ns_id: int,
    threads: int,
) -> tuple[list[tuple[Key, float]], int]:
    """Run a statement `truth_sql` built for slice `ns_id` on `threads` threads: the
    readable rows' keys and scores, best first, and how many rows it ranked. Its text
    carries the query, so the query log keeps none of it, and it reads around the cache."""
    rows = await client.query_all(
        sql, dict(params), settings={**TRUTH_READ, "max_threads": threads, **LOG_TEXT_CUT}
    )
    found = [
        (
            (
                ns_id,
                bytes.fromhex(str(r["doc_key_hex"])),
                int(r["content_version"]),
                int(r["chunk"]),
            ),
            float(r["score"]),
        )
        for r in rows
        if int(r["readable"])
    ]
    return found, int(rows[0]["ranked"]) if rows else 0


def recall_rows(
    org_id: int,
    ns_id: int,
    model: str,
    names: Mapping[str, str],
    *,
    wanted: int,
    hits: int,
    probes: int,
) -> list[dict[str, Any]]:
    """One sample's `metering` rows for its slice under `model`, in the current hour, with
    the slice's `org` and `namespace` (`names`)."""
    counts = (
        (RECALL_SAMPLES, 1),
        (RECALL_WANTED, wanted),
        (RECALL_HITS, hits),
        (RECALL_PROBES, probes),
    )
    org, namespace = names["org"], names["namespace"]
    return [
        content_metering.row(org_id, ns_id, org, namespace, recall_metric(kind, model), value)
        for kind, value in counts
    ]


# The kind a recall metric names (`recall_metric`).
_METRIC_KIND = "substring(metric, 1, position(metric, ':') - 1)"
# Each active slice's recall counts under each model over the last `days` days, those since
# that model's newest complete generation's complete row and its probes mark were last
# written, with the model's newest complete generation's lists and the slice's names from
# `placement`. Hours are whole, so samples in the hour of a training or a raise are left
# out.
_RECALL_WINDOWS = (
    "/* content:recall_windows */ SELECT m.org_id AS org_id, m.ns_id AS ns_id, "
    "m.model AS model, any(n.org) AS org, any(n.namespace) AS namespace, "
    "sumIf(m.value, m.kind = {samples:String}) AS samples, "
    "sumIf(m.value, m.kind = {wanted:String}) AS wanted, "
    "sumIf(m.value, m.kind = {hits:String}) AS hits, "
    "sumIf(m.value, m.kind = {probes:String}) AS probes, any(c.lists) AS lists "
    "FROM (SELECT org_id, ns_id, hour, value, "
    f"{_METRIC_KIND} AS kind, "
    "substring(metric, position(metric, ':') + 1) AS model FROM metering "
    f"WHERE {_METRIC_KIND} "
    "IN ({samples:String}, {wanted:String}, {hits:String}, {probes:String}) "
    "AND hour >= now() - toIntervalDay({days:UInt32})) AS m "
    "INNER JOIN (SELECT org_id, ns_id, org, namespace FROM placement FINAL "
    "WHERE state = 'active') AS n ON m.org_id = n.org_id AND m.ns_id = n.ns_id "
    "LEFT JOIN (SELECT org_id, ns_id, model, max(ins_time) AS at, "
    "argMax(list, ins_time) AS lists FROM vector_centres WHERE complete = 1 "
    "GROUP BY org_id, ns_id, model) AS c "
    "ON m.org_id = c.org_id AND m.ns_id = c.ns_id AND m.model = c.model "
    "LEFT JOIN (SELECT org_id, ns_id, "
    "substring(pass, length({mark_prefix:String}) + 1) AS model, max(ins_time) AS at "
    "FROM pass_marks WHERE startsWith(pass, {mark_prefix:String}) "
    "GROUP BY org_id, ns_id, model) AS p "
    "ON m.org_id = p.org_id AND m.ns_id = p.ns_id AND m.model = p.model "
    "WHERE m.hour >= greatest(c.at, p.at) "
    "GROUP BY m.org_id, m.ns_id, m.model ORDER BY m.org_id, m.ns_id, m.model"
)


async def recall_windows(client: ch.ContentShardClient, days: int) -> list[RecallWindow]:
    """Each active slice of the shard with recall counts in its window under a model: the
    last `days` days, since that model's last training or raise. A scan of the shard's
    `metering` rows."""
    params = {
        "samples": RECALL_SAMPLES,
        "wanted": RECALL_WANTED,
        "hits": RECALL_HITS,
        "probes": RECALL_PROBES,
        "mark_prefix": _PROBES,
        "days": days,
    }
    rows = await client.query_all(_RECALL_WINDOWS, params)
    return [
        RecallWindow(
            int(r["org_id"]),
            int(r["ns_id"]),
            str(r["org"]),
            str(r["namespace"]),
            str(r["model"]),
            int(r["samples"]),
            int(r["wanted"]),
            int(r["hits"]),
            int(r["probes"]),
            int(r["lists"]),
        )
        for r in rows
    ]
