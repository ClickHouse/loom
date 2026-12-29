"""The statements and rows of a content shard's vector search: code rows, centre
generations, bitmap rows and their rebuild (docs/architecture/content-shards.md#code-rows),
and a slice's training, centre recompute and coverage
(docs/architecture/content-shards.md#training). Each statement runs on the shard's client
(`ch.ContentShardClient`), which sends it as a decision, and starts with its marker. The
read of the vectors a batch codes again and the read of a slice's marks are reads by key
and send `ch.SHARD_KEYED_READ`; the centres' reads, the rebuild's and a training's scans
keep the defaults.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import AsyncGenerator, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

import numpy as np
from clickhouse_connect.driver.external import ExternalData

from server.core import ch, ch_params, ch_stream, governance_journal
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
    COARSE,
    COMPLETE,
    FINE,
    GENERATION_SHIFT,
    LISTS_PER_GENERATION,
    Centres,
    ChunkVector,
    Generation,
    centres_of,
)
from server.knowledge.store import access_groups as group_store

# The `pass_marks` passes a slice's training reads and writes: its own mark, the probes
# the recall check raised, and the masking pass's watermark, which the mark records.
TRAINING: Final = "training"
PROBES: Final = "probes"
MASKING: Final = "masking"

# Each generation of the namespace's centres on the shard, by model: whether its complete
# row is stored, the rows and lists that row records, and its rows' newest `ins_time`,
# which a recomputed centre moves.
_GENERATIONS = (
    "/* content:vector_generations */ SELECT model, generation, max(complete) AS complete, "
    "maxIf(vector_centres.rows, vector_centres.complete = 1) AS rows, "
    "maxIf(vector_centres.list, vector_centres.complete = 1) AS lists, "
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
        )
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
