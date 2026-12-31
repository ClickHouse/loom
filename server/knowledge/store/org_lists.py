"""The statements and rows of an org's IVF lists (docs/architecture/content-shards.md#org-lists):
on the cell's ClickHouse, `loom.content_org_lists`, which holds each org's centre set; on a
content shard, `vector_codes_org`, which holds each chunk's code row under its org list.
ClickHouse-only and Loom Lite never call this module: only content shards, which the
Postgres authority alone has, fill either table.

A shard statement goes through the shard's client (`ch.ContentShardClient`), which sends it
as a decision; a cell statement through the cell's client. A shard statement that names
versions names their content versions too, which `vector_codes_org`'s set index on
`content_version` reads, since the table's key leads with the org list. A list of keys,
versions, lists or namespaces is bound in as many parameters as one form field each
carries (`ch_params.one_of`), and a delete that binds one sends them as form fields. The
deletes run under the housekeeping path `knowledge.org_lists` of the governance journal:
no search reads the rows they remove.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from itertools import groupby
from typing import Any, Final, NamedTuple

import numpy as np

from server.core import ch, ch_params, ch_stream, governance_journal
from server.knowledge.domain import org_lists as domain
from server.knowledge.domain.access_groups import PRINCIPAL_ALL
from server.knowledge.domain.content_vectors import sign_code
from server.knowledge.domain.org_lists import (
    CENTRE,
    COMPLETE,
    COUNT,
    COVERED,
    GENERATION,
    MID,
    RELISTED,
    SUBTRACTED,
    SUMMED,
    SUMMING,
    SWEPT,
    TOP,
    SummedVersion,
)
from server.knowledge.domain.vector_lists import (
    GENERATION_SHIFT,
    LISTS_PER_GENERATION,
    UNTRAINED,
    newest_of,
    quantized,
)
from server.knowledge.store.content_postings import DOC_KEY8

TABLE: Final = "loom.content_org_lists"
SHARD_TABLE: Final = "vector_codes_org"
# The types of a version's key, (ns_id, doc_key, content_version), and of one of a
# namespace, (doc_key, content_version), as a statement binds them.
_VERSION_KEY: Final = "Tuple(UInt64, FixedString(16), UInt64)"
_DOC_VERSION: Final = "Tuple(FixedString(16), UInt64)"

# A namespace on a shard: (shard, ns_id).
Pair = tuple[int, int]


def _one_of(
    params: dict[str, Any], column: str, values: Collection[Any], name: str, of: str
) -> str:
    """SQL that holds where `column` is one of `values`, bound into `params` in as many
    parameters as one form field each carries (`ch_params.one_of`)."""
    term, bound = ch_params.one_of(column, sorted(values), name, of=of)
    params.update(bound)
    return term


# -- the cell's centre set -----------------------------------------------------------------

# Every row of an org's sets but the sums, the trained centres and the subtraction records,
# merged: the trees, the generations, the namespaces' records and the counts.
_STATE = (
    "/* content:org_lists_state */ SELECT model, generation, level, list, shard, ns_id, run, "
    "parent, first, lists, dim, centre, scale, rows, "
    "toUnixTimestamp64Milli(ins_time) AS ins_ms "
    "FROM loom.content_org_lists FINAL WHERE org_id = {org_id:UInt64} "
    "AND level IN {levels:Array(UInt8)}"
)
_STATE_LEVELS: Final = [
    TOP,
    MID,
    GENERATION,
    RELISTED,
    SUMMED,
    SUMMING,
    COVERED,
    COUNT,
    COMPLETE,
    SWEPT,
]
# Every generation of the org with a row of any level, a generation's own row or not.
_PRESENT = (
    "/* content:org_lists_present */ SELECT DISTINCT model, generation "
    "FROM loom.content_org_lists WHERE org_id = {org_id:UInt64} AND level != {count:UInt8}"
)
# The orgs of `org_ids` that hold a generation of any model.
_HOLDERS = (
    "/* content:org_lists_holders */ SELECT DISTINCT org_id FROM loom.content_org_lists "
    "WHERE {orgs_in} AND level = {level:UInt8}"
)
# Lists of one generation with what their centres come from: the sums and member counts
# (`size`) the masking pass added and subtracted, and the trained centre.
_LEAVES = (
    "/* content:org_lists_leaves */ SELECT list, sumForEachMergeIf(sums, level = {fine:UInt8}) "
    "AS sums, sumIf(size, level = {fine:UInt8}) AS size, "
    "anyIf(centre, level = {centre_level:UInt8}) AS centre, "
    "anyIf(scale, level = {centre_level:UInt8}) AS scale "
    "FROM loom.content_org_lists WHERE org_id = {org_id:UInt64} "
    "AND model = {model:String} AND generation = {generation:UInt8} "
    "AND level IN ({fine:UInt8}, {centre_level:UInt8}) AND {lists_in} GROUP BY list ORDER BY list"
)
# The lists of one generation with a member in their sums.
_FILLED = (
    "/* content:org_lists_filled */ SELECT list FROM loom.content_org_lists "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND generation = {generation:UInt8} AND level = {fine:UInt8} "
    "GROUP BY list HAVING sum(size) > 0"
)
# The subtraction records of a shard among some versions.
_SUBTRACTED = (
    "/* content:org_lists_subtracted */ SELECT generation, ns_id, hex(doc_key) AS doc_key_hex, "
    "content_version FROM loom.content_org_lists WHERE org_id = {org_id:UInt64} "
    "AND model = {model:String} AND generation IN {generations:Array(UInt8)} "
    "AND level = {level:UInt8} AND list = 0 AND shard = {shard:UInt64} AND {keys_in}"
)
_DROP_GENERATION = (
    "/* content:org_lists_drop */ DELETE FROM loom.content_org_lists "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND generation = {generation:UInt8}"
)
_DROP_LEVELS = (
    "/* content:org_lists_drop */ DELETE FROM loom.content_org_lists "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND generation = {generation:UInt8} AND level IN {levels:Array(UInt8)}"
)
_DROP_MODEL = (
    "/* content:org_lists_drop */ DELETE FROM loom.content_org_lists "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String}"
)
_DROP_ORGS = "/* content:org_lists_drop */ DELETE FROM loom.content_org_lists WHERE {orgs_in}"
_DROP_ORGS_LEVELS = (
    "/* content:org_lists_drop */ DELETE FROM loom.content_org_lists "
    "WHERE {orgs_in} AND level IN {levels:Array(UInt8)}"
)
_DROP_EVERY = "/* content:org_lists_drop */ DELETE FROM loom.content_org_lists WHERE 1"
# Some namespaces' records on a shard under a model, every generation: their re-lists, the
# sums that added them, their sweep, coverage and subtractions. No other row names a
# namespace.
_FORGET_NAMESPACES = (
    "/* content:org_lists_drop */ DELETE FROM loom.content_org_lists "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String} AND shard = {shard:UInt64} "
    "AND {ns_in}"
)


class TopNode(NamedTuple):
    """A top node: its id among the generation's top nodes, and its centre."""

    node: int
    centre: list[int]
    scale: float


class MidNode(NamedTuple):
    """A middle node: its id, its top node (`parent`), and its lists' id range from
    `first`."""

    node: int
    parent: int
    first: int
    lists: int
    centre: list[int]
    scale: float


def _vector(values: Sequence[int], scale: float) -> np.ndarray:
    return np.asarray(values, dtype=np.float32) * np.float32(scale)


@dataclass(frozen=True)
class GenerationState:
    """One generation of an org's set under a model, as its rows on the cell record it."""

    model: str
    generation: int
    lists: int
    rows: int
    dim: int
    ins_ms: int
    complete: bool = False
    # Per namespace on a shard: the rows its re-list placed, the list id below which its
    # members are in the sums, and whether they all are.
    relisted: dict[Pair, int] = field(default_factory=dict)
    summed: dict[Pair, int] = field(default_factory=dict)
    covered: set[Pair] = field(default_factory=set)
    # The namespaces its first re-list of every serving one swept (`SWEPT`): the generation
    # is complete once those still serving are covered, whatever namespaces arrive later.
    awaited: set[Pair] = field(default_factory=set)
    top: list[TopNode] = field(default_factory=list)
    mid: list[MidNode] = field(default_factory=list)

    @cached_property
    def upper(self) -> domain.Upper:
        """The upper levels for a lookup, built once a state: the top and middle nodes in id
        order, each middle node with its top node's index and its lists' id range."""
        tops = sorted(self.top)
        top_at = {t.node: i for i, t in enumerate(tops)}
        mids = sorted(self.mid)
        top = np.stack([_vector(t.centre, t.scale) for t in tops]) if tops else np.zeros((0, 0))
        mid = np.stack([_vector(m.centre, m.scale) for m in mids]) if mids else np.zeros((0, 0))
        return domain.Upper(
            self.generation,
            self.lists,
            top.astype(np.float32),
            mid.astype(np.float32),
            np.asarray([top_at[m.parent] for m in mids], dtype=np.int64),
            [(m.first, m.lists) for m in mids],
        )


@dataclass(frozen=True)
class OrgState:
    """An org's sets on the cell: each generation by (model, generation), and its last
    count of its code rows on each shard."""

    org_id: int
    generations: dict[tuple[str, int], GenerationState]
    counts: dict[int, int]

    def of(self, model: str) -> list[GenerationState]:
        return [g for (m, _), g in sorted(self.generations.items()) if m == model]


def _generation(model: str, generation: int, rows: Sequence[Mapping[str, Any]]) -> GenerationState:
    """A generation from its rows, one of them its own (`GENERATION`)."""
    [own] = [r for r in rows if int(r["level"]) == GENERATION]
    g = GenerationState(
        model,
        generation,
        lists=int(own["lists"]),
        rows=int(own["rows"]),
        dim=int(own["dim"]),
        ins_ms=int(own["ins_ms"]),
        complete=any(int(r["level"]) == COMPLETE for r in rows),
    )
    runs_of: dict[Pair, set[int]] = defaultdict(set)
    reached: dict[tuple[int, int], int] = defaultdict(int)
    for r in rows:
        level, pair = int(r["level"]), (int(r["shard"]), int(r["ns_id"]))
        if level == RELISTED:
            g.relisted[pair] = int(r["rows"])
        elif level == SUMMING:
            runs_of[pair].add(int(r["run"]))
        elif level == SUMMED:
            at = (pair[0], int(r["run"]))
            reached[at] = max(reached[at], int(r["list"]))
        elif level == COVERED:
            g.covered.add(pair)
        elif level == SWEPT:
            g.awaited.add(pair)
        elif level == TOP:
            g.top.append(TopNode(int(r["list"]), list(r["centre"]), float(r["scale"])))
        elif level == MID:
            g.mid.append(
                MidNode(
                    int(r["list"]),
                    int(r["parent"]),
                    int(r["first"]),
                    int(r["lists"]),
                    list(r["centre"]),
                    float(r["scale"]),
                )
            )
    for pair, runs in runs_of.items():
        g.summed[pair] = max(reached[(pair[0], run)] for run in runs)
    return g


async def state(org_id: int, *, client: Any = None) -> OrgState:
    """The org's sets as the cell holds them now, merged (`FINAL`), in one read: each
    generation with its own row, and the shards the org's code rows were last counted on."""
    rows = await (client or ch.get_client()).query_all(
        _STATE, {"org_id": org_id, "levels": _STATE_LEVELS}
    )
    by_generation: dict[tuple[str, int], list[Mapping[str, Any]]] = defaultdict(list)
    counts: dict[int, int] = {}
    for r in rows:
        if int(r["level"]) == COUNT:
            if int(r["rows"]):
                counts[int(r["shard"])] = int(r["rows"])
        else:
            by_generation[(str(r["model"]), int(r["generation"]))].append(r)
    generations = {
        key: _generation(*key, found)
        for key, found in by_generation.items()
        if any(int(r["level"]) == GENERATION for r in found)
    }
    return OrgState(org_id, generations, counts)


async def present(org_id: int, *, client: Any = None) -> set[tuple[str, int]]:
    """Every (model, generation) of the org with a row on the cell, its own row or not: a
    deletion cut short after its first step leaves the rest."""
    rows = await (client or ch.get_client()).query_all(_PRESENT, {"org_id": org_id, "count": COUNT})
    return {(str(r["model"]), int(r["generation"])) for r in rows}


async def holders(org_ids: Collection[int], *, client: Any = None) -> set[int]:
    """The orgs of `org_ids` with a set of any model on the cell."""
    if not org_ids:
        return set()
    params: dict[str, Any] = {"level": GENERATION}
    sql = _HOLDERS.replace("{orgs_in}", _one_of(params, "org_id", org_ids, "org_ids", "UInt64"))
    rows = await (client or ch.get_client()).query_all(sql, params)
    return {int(r["org_id"]) for r in rows}


async def leaves(
    org_id: int,
    model: str,
    generation: int,
    lists: Collection[int],
    *,
    from_sums: bool,
    client: Any = None,
) -> domain.Leaves:
    """The `lists` of a generation with their centres: the unit mean of their sums with
    `from_sums` (a complete generation's), zero for a list no member holds, else the trained
    centre."""
    if not lists:
        return domain.Leaves(np.zeros(0, dtype=np.int64), np.zeros((0, 0)))
    params: dict[str, Any] = {
        "org_id": org_id,
        "model": model,
        "generation": generation,
        "fine": domain.FINE,
        "centre_level": CENTRE,
    }
    sql = _LEAVES.replace("{lists_in}", _one_of(params, "list", lists, "lists", "UInt32"))
    rows = await (client or ch.get_client()).query_all(sql, params)
    found = np.asarray([int(r["list"]) for r in rows], dtype=np.int64)
    if from_sums:
        width = max((len(r["sums"]) for r in rows), default=0)
        sums = np.zeros((len(rows), width), dtype=np.int64)
        for i, r in enumerate(rows):
            if r["sums"]:
                sums[i, : len(r["sums"])] = r["sums"]
        sizes = np.asarray([int(r["size"]) for r in rows], dtype=np.int64)
        return domain.Leaves(found, domain.centres_from_sums(sums, sizes))
    centres = [_vector(r["centre"], float(r["scale"])) for r in rows]
    width = max((len(c) for c in centres), default=0)
    out = np.zeros((len(rows), width), dtype=np.float64)
    for i, c in enumerate(centres):
        out[i, : len(c)] = c
    return domain.Leaves(found, out)


async def filled_lists(org_id: int, model: str, generation: int, *, client: Any = None) -> set[int]:
    """The lists of `generation` with a member in their sums."""
    rows = await (client or ch.get_client()).query_all(
        _FILLED, {"org_id": org_id, "model": model, "generation": generation, "fine": domain.FINE}
    )
    return {int(r["list"]) for r in rows}


async def subtracted(
    org_id: int,
    model: str,
    shard: int,
    generations: Collection[int],
    keys: Collection[tuple[int, bytes, int]],
    *,
    client: Any = None,
) -> set[tuple[int, int, bytes, int]]:
    """Of the versions `keys` (ns_id, doc_key, content_version), the (generation, …) whose
    members on `shard` were subtracted already."""
    if not keys or not generations:
        return set()
    params: dict[str, Any] = {
        "org_id": org_id,
        "model": model,
        "shard": shard,
        "level": SUBTRACTED,
        "generations": sorted(generations),
    }
    term = _one_of(params, "(ns_id, doc_key, content_version)", keys, "keys", _VERSION_KEY)
    rows = await (client or ch.get_client()).query_all(
        _SUBTRACTED.replace("{keys_in}", term), params
    )
    return {
        (
            int(r["generation"]),
            int(r["ns_id"]),
            bytes.fromhex(str(r["doc_key_hex"])),
            int(r["content_version"]),
        )
        for r in rows
    }


def _names(org: str, org_id: int, model: str, generation: int) -> dict[str, Any]:
    return {"org": org, "org_id": org_id, "model": model, "generation": generation}


def tree_rows(
    org: str, org_id: int, model: str, tree: domain.Tree, *, generation: int, rows: int
) -> list[dict[str, Any]]:
    """A new generation's rows: its top and middle nodes, each list's trained centre and
    the generation's own row, which writers code into from then."""
    names = _names(org, org_id, model, generation)
    out: list[dict[str, Any]] = []
    for i, (values, scale) in enumerate(quantized(tree.top)):
        out.append({**names, "level": TOP, "list": i, "centre": values, "scale": scale})
    ranges = domain.mid_ranges(tree.leaf_parent, len(tree.mid))
    for i, (values, scale) in enumerate(quantized(tree.mid)):
        first, count = ranges[i]
        out.append(
            {
                **names,
                "level": MID,
                "list": i,
                "parent": int(tree.mid_parent[i]),
                "first": domain.list_id(generation, first) if count else 0,
                "lists": count,
                "centre": values,
                "scale": scale,
            }
        )
    for i, (values, scale) in enumerate(quantized(tree.leaves)):
        out.append(
            {
                **names,
                "level": CENTRE,
                "list": domain.list_id(generation, i),
                "centre": values,
                "scale": scale,
            }
        )
    out.append(
        {
            **names,
            "level": GENERATION,
            "lists": len(tree.leaves),
            "dim": tree.leaves.shape[1],
            "rows": rows,
        }
    )
    return out


def record_row(
    org: str, org_id: int, model: str, generation: int, level: int, **values: Any
) -> dict[str, Any]:
    """A record row of a generation (`RELISTED`, `SWEPT`, `SUMMING`, `SUMMED`, `COVERED`,
    `COMPLETE`, `SUBTRACTED`) or a shard's count (`COUNT`, generation 0)."""
    return {**_names(org, org_id, model, generation), "level": level, **values}


def delta_rows(
    org: str,
    org_id: int,
    model: str,
    sums: Mapping[int, np.ndarray],
    members: Mapping[int, int],
) -> list[dict[str, Any]]:
    """The `FINE` rows adding each list's `sums` and its count of `members` (`size`), by
    list id, each in its own generation."""
    return [
        {
            **_names(org, org_id, model, domain.generation_of(lst)),
            "level": domain.FINE,
            "list": lst,
            "delta": [int(x) for x in sums[lst]],
            "size": int(members[lst]),
        }
        for lst in sorted(sums)
    ]


# Each column's default, for a row that leaves out a column another row of its insert names:
# one insert sends every row with the same columns.
_DEFAULTS: Final[Mapping[str, Any]] = {
    "list": 0,
    "shard": 0,
    "ns_id": 0,
    "doc_key": bytes(16),
    "content_version": 0,
    "run": 0,
    "parent": 0,
    "first": 0,
    "lists": 0,
    "dim": 0,
    "centre": [],
    "scale": 0.0,
    "delta": [],
    "size": 0,
    "rows": 0,
}


async def insert(rows: Sequence[Mapping[str, Any]], *, token: str = "", client: Any = None) -> None:
    """One insert into the cell's table: one block, so a delta and the record that names it
    land together or not at all. A retry under `token` adds nothing twice."""
    if not rows:
        return
    named = {c for r in rows for c in r}
    full = [{**{c: _DEFAULTS[c] for c in named - r.keys()}, **r} for r in rows]
    settings = {"insert_deduplication_token": token} if token else None
    await (client or ch.get_client()).insert(TABLE, full, settings)


async def drop_generation(org: str, org_id: int, model: str, generation: int) -> None:
    """Delete every row of one generation of the org's set under `model`."""
    with governance_journal.not_journalled("knowledge.org_lists"):
        await ch.mutate_org(
            [org], _DROP_GENERATION, {"org_id": org_id, "model": model, "generation": generation}
        )


async def drop_levels(
    org: str, org_id: int, model: str, generation: int, levels: Sequence[int]
) -> None:
    """Delete one generation's rows at `levels`."""
    with governance_journal.not_journalled("knowledge.org_lists"):
        await ch.mutate_org(
            [org],
            _DROP_LEVELS,
            {"org_id": org_id, "model": model, "generation": generation, "levels": list(levels)},
        )


async def drop_model(org: str, org_id: int, model: str) -> None:
    """Delete the org's set under `model`, every generation."""
    with governance_journal.not_journalled("knowledge.org_lists"):
        await ch.mutate_org([org], _DROP_MODEL, {"org_id": org_id, "model": model})


async def drop_orgs(orgs: Mapping[int, str], levels: Sequence[int] = ()) -> None:
    """Delete the sets of `orgs` (org id to name) under every model in one statement, only
    their rows at `levels` when given: after a restore of their rows on a content shard,
    whose sums may count members the restored rows lack."""
    if not orgs:
        return
    params: dict[str, Any] = {}
    term = _one_of(params, "org_id", orgs.keys(), "org_ids", "UInt64")
    sql = _DROP_ORGS
    if levels:
        sql = _DROP_ORGS_LEVELS
        params["levels"] = list(levels)
    with governance_journal.not_journalled("knowledge.org_lists"):
        await ch.mutate_org(
            sorted(orgs.values()), sql.replace("{orgs_in}", term), params, form_params=True
        )


async def drop_every(client: Any = None) -> None:
    """Delete every org's sets: after a restore of the cell's ClickHouse, whose sums may
    predate subtractions whose rows are gone."""
    with governance_journal.not_journalled("knowledge.org_lists"):
        await ch.mutate_org(None, _DROP_EVERY, client=client)


async def forget_namespaces(
    org: str,
    org_id: int,
    model: str,
    shard: int,
    ns_ids: Collection[int],
    *,
    client: Any = None,
) -> None:
    """Delete the records of the namespaces `ns_ids` on a shard under `model`, in one
    statement: their members left the sums."""
    if not ns_ids:
        return
    params: dict[str, Any] = {"org_id": org_id, "model": model, "shard": shard}
    sql = _FORGET_NAMESPACES.replace("{ns_in}", _one_of(params, "ns_id", ns_ids, "ns", "UInt64"))
    with governance_journal.not_journalled("knowledge.org_lists"):
        await ch.mutate_org([org], sql, params, form_params=True, client=client)


# -- the shard's code rows -----------------------------------------------------------------


def code_row(
    org_id: int,
    ns_id: int,
    model: str,
    key: tuple[bytes, int, int],
    values: np.ndarray,
    *,
    list_: int,
    group_index: int,
    summed: bool = False,
    ins_time: datetime | None = None,
) -> dict[str, Any]:
    """The `vector_codes_org` row of a chunk version's vector under its org list: as its
    `vector_codes` row, with `summed` set when a re-list placed it, so its generation's sums
    hold it."""
    doc_key, content_version, chunk = key
    row: dict[str, Any] = {
        "org_id": org_id,
        "ns_id": ns_id,
        "model": model,
        "list": list_,
        "doc_key": doc_key,
        "content_version": content_version,
        "chunk": chunk,
        "code": list(sign_code(values)),
        "group_index": group_index,
        "summed": int(summed),
    }
    if ins_time is not None:
        row["ins_time"] = ins_time
    return row


def generation_range(generation: int) -> tuple[int, int]:
    first = generation << GENERATION_SHIFT
    return first, first + LISTS_PER_GENERATION - 1


# The org's code rows on the shard as the bitmaps count them: the `ALL` row of each of its
# namespaces there, by key.
_ROWS = (
    "/* content:org_rows */ SELECT ns_id, sum(row_count) AS n FROM access_principal_groups "
    "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND principal = {r_all:FixedString(16)} GROUP BY ns_id"
)
# Each namespace's complete slice generations under a model, and its code rows by
# generation: a slice's code rows are those of its newest complete generation.
_SLICE_GENERATIONS = (
    "/* content:org_slice_generations */ SELECT ns_id, generation FROM vector_centres "
    "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} AND model = {model:String} "
    "AND complete = 1 GROUP BY ns_id, generation"
)
_SLICE_ROWS = (
    "/* content:org_slice_rows */ SELECT ns_id, bitShiftRight(list, {shift:UInt8}) AS generation, "
    "count() AS n FROM vector_codes WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND model = {model:String} GROUP BY ns_id, generation"
)
# Of some versions of a namespace, those whose newest head is one of `states`, by `heads`'
# key. A version with no head row yet is none of them.
_HEADS_IN = (
    "/* content:org_relist_heads */ SELECT hex(doc_key) AS doc_key_hex, content_version "
    "FROM heads WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND {keys_in} "
    "GROUP BY doc_key, content_version "
    "HAVING toString(argMax(state, head_version)) IN {states:Array(String)}"
)
_DROP_VERSIONS = (
    "/* content:org_relist_drop */ DELETE FROM vector_codes_org WHERE org_id = {org_id:UInt64} "
    "AND model = {model:String} AND list BETWEEN {first:UInt32} AND {last:UInt32} "
    "AND ns_id = {ns_id:UInt64} AND summed = {summed:UInt8} AND {versions_in} AND {keys_in}"
)
# The namespaces of some with summed rows of a generation, which a re-list cut short left.
_RELISTED_LEFT = (
    "/* content:org_relist_left */ SELECT DISTINCT ns_id FROM vector_codes_org "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND list BETWEEN {first:UInt32} AND {last:UInt32} AND {ns_in} AND summed = 1"
)
_DROP_RELISTED = (
    "/* content:org_relist_drop */ DELETE FROM vector_codes_org WHERE org_id = {org_id:UInt64} "
    "AND model = {model:String} AND list BETWEEN {first:UInt32} AND {last:UInt32} "
    "AND {ns_in} AND summed = 1"
)
_DROP_OTHER = (
    "/* content:org_generation_delete */ DELETE FROM vector_codes_org "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND bitShiftRight(list, {shift:UInt8}) NOT IN {keep:Array(UInt8)}"
)
_DROP_ORG_MODEL = (
    "/* content:org_generation_delete */ DELETE FROM vector_codes_org "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String}"
)
_DROP_NS_MODEL = (
    "/* content:org_model_space_delete */ DELETE FROM vector_codes_org "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String} AND {ns_in}"
)
# Every row of some orgs on a restored shard, or of some restored namespaces of one org on
# another shard, which no set holds.
_DROP_RESTORED = "/* content:org_restore_delete */ DELETE FROM vector_codes_org WHERE {orgs_in}"
_DROP_RESTORED_NS = (
    "/* content:org_restore_ns_delete */ DELETE FROM vector_codes_org "
    "WHERE org_id = {org_id:UInt64} AND {ns_in}"
)
# Some namespaces' summed rows of a generation on the shard by range of lists: what the
# masking pass adds.
_RANGES = (
    "/* content:org_ranges */ SELECT intDiv(bitAnd(list, {mask:UInt32}), {span:UInt32}) AS r, "
    "count() AS n FROM vector_codes_org WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND list BETWEEN {first:UInt32} AND {last:UInt32} AND {ns_in} "
    "AND summed = 1 GROUP BY r ORDER BY r"
)
# A range's summed rows of some namespaces, each key once, with its int8 vector read by
# key. A row whose vector is gone comes with `found` 0: a version masked before the sums,
# whose rows never count.
_RANGE_ROWS = (
    "/* content:org_range_rows */ WITH o AS (SELECT list, ns_id, doc_key, content_version, chunk "
    "FROM vector_codes_org WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND list BETWEEN {first:UInt32} AND {last:UInt32} AND {ns_in} "
    "AND summed = 1 LIMIT 1 BY list, ns_id, doc_key, content_version, chunk) "
    "SELECT o.list AS list, o.ns_id AS ns_id, length(x.vector) = {dim:UInt32} AS found, "
    "CAST(if(found, x.vector, arrayWithConstant({dim:UInt32}, toInt8(0))) AS Array(Float32)) "
    "AS vec FROM o LEFT JOIN (SELECT ns_id, doc_key, content_version, chunk, vector "
    "FROM vectors WHERE content_version IN (SELECT content_version FROM o) "
    "AND org_id = {org_id:UInt64} AND model = {model:String} "
    "LIMIT 1 BY content_version, ns_id, doc_key, chunk) AS x ON o.ns_id = x.ns_id "
    "AND o.doc_key = x.doc_key AND o.content_version = x.content_version AND o.chunk = x.chunk"
)
_RANGE_ROW: Final = (
    ("list", "<u4"),
    ("ns_id", "<u8"),
    ("found", "u1"),
    ("vec", ch_stream.VECTOR),
)
# The rows of some lists that no re-list placed, each key once, with their int8 vectors and
# what a move to another list keeps: the compaction pass moves an emptied list's rows.
_LIST_ROWS = (
    "/* content:org_list_rows */ WITH o AS (SELECT list, ns_id, doc_key, content_version, chunk, "
    "group_index, ins_time FROM vector_codes_org WHERE org_id = {org_id:UInt64} "
    "AND model = {model:String} AND {lists_in} AND summed = 0 "
    "ORDER BY ins_time DESC LIMIT 1 BY list, ns_id, doc_key, content_version, chunk) "
    "SELECT o.list AS list, o.ns_id AS ns_id, o.doc_key AS doc_key, "
    "o.content_version AS content_version, o.chunk AS chunk, o.group_index AS group_index, "
    "toUnixTimestamp64Milli(o.ins_time) AS ins_ms, length(x.vector) = {dim:UInt32} AS found, "
    "CAST(if(found, x.vector, arrayWithConstant({dim:UInt32}, toInt8(0))) AS Array(Float32)) "
    "AS vec FROM o LEFT JOIN (SELECT ns_id, doc_key, content_version, chunk, vector "
    "FROM vectors WHERE content_version IN (SELECT content_version FROM o) "
    "AND org_id = {org_id:UInt64} AND model = {model:String} "
    "LIMIT 1 BY content_version, ns_id, doc_key, chunk) AS x ON o.ns_id = x.ns_id "
    "AND o.doc_key = x.doc_key AND o.content_version = x.content_version AND o.chunk = x.chunk"
)
_LIST_ROW: Final = (
    ("list", "<u4"),
    ("ns_id", "<u8"),
    ("doc_key", "V16"),
    ("content_version", "<u8"),
    ("chunk", "<u4"),
    ("group_index", "<u4"),
    ("ins_ms", "<i8"),
    ("found", "u1"),
    ("vec", ch_stream.VECTOR),
)
# Lists of a generation that hold a row on the shard.
_HELD_LISTS = (
    "/* content:org_held_lists */ SELECT DISTINCT list FROM vector_codes_org "
    "WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND list BETWEEN {first:UInt32} AND {last:UInt32}"
)
# The rows a move took out of their lists, by their old key.
_DROP_MOVED = (
    "/* content:org_list_move */ DELETE FROM vector_codes_org WHERE org_id = {org_id:UInt64} "
    "AND model = {model:String} AND {lists_in} AND summed = 0 AND {versions_in} AND {keys_in}"
)


async def org_rows_by_ns(
    client: ch.ContentShardClient, org_id: int, ns_ids: Collection[int]
) -> dict[int, int]:
    """The org's code rows on the shard by namespace of `ns_ids`, upper bounds: the bitmaps'
    count of each, read by key."""
    if not ns_ids:
        return {}
    rows = await client.query_all(
        _ROWS,
        {"org_id": org_id, "ns": sorted(ns_ids), "r_all": PRINCIPAL_ALL},
        settings=ch.SHARD_KEYED_READ,
    )
    return {int(r["ns_id"]): int(r["n"] or 0) for r in rows}


async def slice_rows(
    client: ch.ContentShardClient, org_id: int, ns_ids: Collection[int], model: str
) -> dict[int, int]:
    """Each namespace of `ns_ids`'s code rows on the shard under `model` in its newest
    complete generation, or its untrained list's, as a slice's training counts them."""
    if not ns_ids:
        return {}
    params = {"org_id": org_id, "ns": sorted(ns_ids), "model": model}
    complete: dict[int, list[int]] = defaultdict(list)
    for r in await client.query_all(_SLICE_GENERATIONS, params):
        complete[int(r["ns_id"])].append(int(r["generation"]))
    coded = {
        (int(r["ns_id"]), int(r["generation"])): int(r["n"])
        for r in await client.query_all(_SLICE_ROWS, {**params, "shift": GENERATION_SHIFT})
    }
    out = {}
    for ns_id in ns_ids:
        newest = newest_of(complete.get(ns_id, ()), lambda g: g)
        out[ns_id] = coded.get((ns_id, UNTRAINED if newest is None else newest), 0)
    return out


async def heads_in(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    keys: Collection[tuple[bytes, int]],
    states: Collection[str],
) -> set[tuple[bytes, int]]:
    """Of the versions `keys` (doc_key, content_version), those whose newest head is one of
    `states`, read under the shard client's sequential consistency."""
    if not keys:
        return set()
    params: dict[str, Any] = {"org_id": org_id, "ns_id": ns_id, "states": sorted(states)}
    term = _one_of(params, "(doc_key, content_version)", keys, "keys", _DOC_VERSION)
    rows = await client.query_all(
        _HEADS_IN.replace("{keys_in}", term), params, settings=ch.SHARD_KEYED_READ
    )
    return {(bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"])) for r in rows}


async def drop_versions(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    generation: int,
    ns_id: int,
    keys: Collection[tuple[bytes, int]],
    *,
    summed: bool,
) -> None:
    """Delete the rows of `generation` of the versions `keys` of one namespace, summed or
    not."""
    if not keys:
        return
    first, last = generation_range(generation)
    params: dict[str, Any] = {
        "org_id": org_id,
        "model": model,
        "first": first,
        "last": last,
        "ns_id": ns_id,
        "summed": int(summed),
    }
    sql = _DROP_VERSIONS.replace(
        "{versions_in}",
        _one_of(params, "content_version", {cv for _, cv in keys}, "versions", "UInt64"),
    ).replace(
        "{keys_in}", _one_of(params, "(doc_key, content_version)", keys, "keys", _DOC_VERSION)
    )
    with governance_journal.not_journalled("knowledge.org_lists"):
        await client.execute(sql, params, form_params=True)


def _generation_params(org_id: int, model: str, generation: int) -> dict[str, Any]:
    first, last = generation_range(generation)
    return {"org_id": org_id, "model": model, "first": first, "last": last}


async def relisted_left(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    generation: int,
    ns_ids: Collection[int],
) -> set[int]:
    """The namespaces of `ns_ids` with summed rows of `generation` on the shard, in one
    read: what a re-list cut short left."""
    if not ns_ids:
        return set()
    params = _generation_params(org_id, model, generation)
    sql = _RELISTED_LEFT.replace("{ns_in}", _one_of(params, "ns_id", ns_ids, "ns", "UInt64"))
    return {int(r["ns_id"]) for r in await client.query_all(sql, params)}


async def drop_relisted(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    generation: int,
    ns_ids: Collection[int],
) -> None:
    """Delete the summed rows of `generation` of the namespaces `ns_ids`, which a re-list
    cut short left: none is summed until its re-list is recorded."""
    if not ns_ids:
        return
    params = _generation_params(org_id, model, generation)
    sql = _DROP_RELISTED.replace("{ns_in}", _one_of(params, "ns_id", ns_ids, "ns", "UInt64"))
    with governance_journal.not_journalled("knowledge.org_lists"):
        await client.execute(sql, params, form_params=True)


async def drop_other(
    client: ch.ContentShardClient, org_id: int, model: str, keep: Collection[int]
) -> None:
    """Delete the org's rows under `model` of every generation but `keep`."""
    with governance_journal.not_journalled("knowledge.org_lists"):
        if keep:
            await client.execute(
                _DROP_OTHER,
                {"org_id": org_id, "model": model, "shift": GENERATION_SHIFT, "keep": sorted(keep)},
            )
        else:
            await client.execute(_DROP_ORG_MODEL, {"org_id": org_id, "model": model})


async def drop_namespace_model(
    client: ch.ContentShardClient, org_id: int, ns_ids: Collection[int], model: str
) -> None:
    """Delete the rows of the namespaces `ns_ids` under a model they no longer serve."""
    if not ns_ids:
        return
    params: dict[str, Any] = {"org_id": org_id, "model": model}
    sql = _DROP_NS_MODEL.replace("{ns_in}", _one_of(params, "ns_id", ns_ids, "ns", "UInt64"))
    with governance_journal.not_journalled("knowledge.org_lists"):
        await client.execute(sql, params, form_params=True)


async def drop_restored(client: ch.ContentShardClient, org_ids: Collection[int]) -> None:
    """Delete every row of the orgs `org_ids` on a restored shard, in one statement: no set
    holds them."""
    if not org_ids:
        return
    params: dict[str, Any] = {}
    sql = _DROP_RESTORED.replace(
        "{orgs_in}", _one_of(params, "org_id", org_ids, "org_ids", "UInt64")
    )
    with governance_journal.not_journalled("knowledge.org_lists"):
        await client.execute(sql, params, form_params=True)


async def drop_restored_namespaces(
    client: ch.ContentShardClient, org_id: int, ns_ids: Collection[int]
) -> None:
    """Delete every row of the org's namespaces `ns_ids` on a shard, in one statement: a
    restore of them on another shard dropped the org's sets, so no set holds them."""
    if not ns_ids:
        return
    params: dict[str, Any] = {"org_id": org_id}
    sql = _DROP_RESTORED_NS.replace("{ns_in}", _one_of(params, "ns_id", ns_ids, "ns", "UInt64"))
    with governance_journal.not_journalled("knowledge.org_lists"):
        await client.execute(sql, params, form_params=True)


async def ranges(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    generation: int,
    ns_ids: Collection[int],
    span: int,
) -> dict[int, int]:
    """Each range of `span` lists of `generation` holding summed rows of the namespaces
    `ns_ids` on the shard, by its first list id, with its rows: one read of the org's rows
    of the generation there for all of them."""
    params = {
        **_generation_params(org_id, model, generation),
        "mask": LISTS_PER_GENERATION - 1,
        "span": span,
    }
    first = params["first"]
    sql = _RANGES.replace("{ns_in}", _one_of(params, "ns_id", ns_ids, "ns", "UInt64"))
    rows = await client.query_all(sql, params)
    return {first + int(r["r"]) * span: int(r["n"]) for r in rows}


class RangeRows(NamedTuple):
    """Summed rows of a range of lists whose vectors are found: each one's list, namespace
    and int8 vector."""

    lists: np.ndarray
    ns_ids: np.ndarray
    values: np.ndarray


async def range_rows(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    ns_ids: Collection[int],
    first: int,
    span: int,
    *,
    dim: int,
) -> RangeRows:
    """The summed rows of the namespaces `ns_ids` in the range of `span` lists from `first`
    whose vectors are found."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "model": model,
        "first": first,
        "last": first + span - 1,
        "dim": dim,
    }
    sql = _RANGE_ROWS.replace("{ns_in}", _one_of(params, "ns_id", ns_ids, "ns", "UInt64"))
    layout = ch_stream.vector_layout(_RANGE_ROW, dim)
    parts = [got async for got in ch_stream.fixed_rows(client, sql, params, layout)]
    got = np.concatenate(parts) if parts else np.zeros(0, dtype=layout)
    got = got[got["found"].astype(bool)]
    return RangeRows(
        got["list"].astype(np.int64), got["ns_id"].astype(np.int64), got["vec"].astype(np.int8)
    )


@dataclass(frozen=True)
class ListRows:
    """Rows of some lists with their int8 vectors, for a move to other lists."""

    lists: np.ndarray
    ns_ids: np.ndarray
    doc_keys: list[bytes]
    versions: np.ndarray
    chunks: np.ndarray
    groups: np.ndarray
    ins_ms: np.ndarray
    values: np.ndarray


async def list_rows(
    client: ch.ContentShardClient, org_id: int, model: str, lists: Sequence[int], *, dim: int
) -> ListRows:
    """The rows of `lists` no re-list placed, whose vectors are found."""
    params: dict[str, Any] = {"org_id": org_id, "model": model, "dim": dim}
    sql = _LIST_ROWS.replace("{lists_in}", _one_of(params, "list", lists, "lists", "UInt32"))
    layout = ch_stream.vector_layout(_LIST_ROW, dim)
    parts = [got async for got in ch_stream.fixed_rows(client, sql, params, layout)]
    got = np.concatenate(parts) if parts else np.zeros(0, dtype=layout)
    got = got[got["found"].astype(bool)]
    return ListRows(
        got["list"].astype(np.int64),
        got["ns_id"].astype(np.int64),
        [bytes(k) for k in got["doc_key"]],
        got["content_version"].astype(np.int64),
        got["chunk"].astype(np.int64),
        got["group_index"].astype(np.int64),
        got["ins_ms"].astype(np.int64),
        got["vec"].astype(np.int8),
    )


async def held_lists(
    client: ch.ContentShardClient, org_id: int, model: str, generation: int
) -> set[int]:
    """The lists of `generation` holding a row on the shard."""
    first, last = generation_range(generation)
    rows = await client.query_all(
        _HELD_LISTS, {"org_id": org_id, "model": model, "first": first, "last": last}
    )
    return {int(r["list"]) for r in rows}


async def drop_moved(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    keys: Collection[tuple[int, int, bytes, int, int]],
) -> None:
    """Delete the rows a move put in other lists, by their old (list, ns_id, doc_key,
    content_version, chunk)."""
    if not keys:
        return
    params: dict[str, Any] = {"org_id": org_id, "model": model}
    sql = (
        _DROP_MOVED.replace(
            "{lists_in}", _one_of(params, "list", {k[0] for k in keys}, "lists", "UInt32")
        )
        .replace(
            "{versions_in}",
            _one_of(params, "content_version", {k[3] for k in keys}, "versions", "UInt64"),
        )
        .replace(
            "{keys_in}",
            _one_of(
                params,
                "(list, ns_id, doc_key, content_version, chunk)",
                keys,
                "keys",
                "Tuple(UInt32, UInt64, FixedString(16), UInt64, UInt32)",
            ),
        )
    )
    with governance_journal.not_journalled("knowledge.org_lists"):
        await client.execute(sql, params, form_params=True)


# -- the masking pass's subtraction --------------------------------------------------------

# Some versions' summed rows, each key once, with their int8 vectors read by key. A row
# whose vector is gone never counted in the sums (`_RANGE_ROWS`) and comes with `found` 0.
_SUMMED_ROWS = (
    "/* content:org_summed_rows */ WITH o AS (SELECT list, ns_id, doc_key, content_version, "
    "chunk FROM vector_codes_org WHERE org_id = {org_id:UInt64} AND model = {model:String} "
    "AND summed = 1 AND {versions_in} AND {keys_in} "
    "LIMIT 1 BY list, ns_id, doc_key, content_version, chunk) "
    "SELECT o.list AS list, o.ns_id AS ns_id, o.doc_key AS doc_key, "
    "o.content_version AS content_version, length(x.vector) = {dim:UInt32} AS found, "
    "CAST(if(found, x.vector, arrayWithConstant({dim:UInt32}, toInt8(0))) AS Array(Float32)) "
    "AS vec FROM o LEFT JOIN (SELECT ns_id, doc_key, content_version, chunk, vector "
    "FROM vectors WHERE content_version IN (SELECT content_version FROM o) "
    "AND org_id = {org_id:UInt64} AND model = {model:String} "
    "LIMIT 1 BY content_version, ns_id, doc_key, chunk) AS x ON o.ns_id = x.ns_id "
    "AND o.doc_key = x.doc_key AND o.content_version = x.content_version AND o.chunk = x.chunk"
)
_SUMMED_ROW: Final = (
    ("list", "<u4"),
    ("ns_id", "<u8"),
    ("doc_key", "V16"),
    ("content_version", "<u8"),
    ("found", "u1"),
    ("vec", ch_stream.VECTOR),
)
# Some namespaces' vectors under a model past a version, a row a chunk, in `vectors`' key
# order: the versions whose summed members leave the sums when the namespaces stop serving
# the model, since a member counts only while its vector is there. The key leads with the
# content version, so the pages read the namespaces' partitions once, each from where the
# last ended. `vector_codes_org` puts the namespace after the list in its key, so each page
# there would read the org's rows on the shard.
_NAMESPACE_VECTORS = (
    "/* content:org_namespace_versions */ SELECT ns_id, hex(doc_key) AS doc_key_hex, "
    "content_version FROM vectors WHERE content_version >= {a_version:UInt64} "
    "AND (content_version, ns_id, doc_key) > "
    "({a_version:UInt64}, {a_ns:UInt64}, {a_doc:FixedString(16)}) "
    "AND org_id = {org_id:UInt64} AND {ns_in} AND model = {model:String}{keys} "
    "ORDER BY content_version, org_id, ns_id, doc_key, chunk LIMIT {limit:UInt32}"
)
# The documents whose first 8 key bytes, big-endian, run over a range: a split's buckets.
_KEY_RANGE = f" AND {DOC_KEY8.format('doc_key')} BETWEEN {{key_lo:UInt64}} AND {{key_hi:UInt64}}"


@dataclass(frozen=True)
class Summed:
    """Summed rows whose vectors are found: each one's list, version key (ns_id, doc_key,
    content_version) and int8 vector."""

    lists: np.ndarray
    keys: list[tuple[int, bytes, int]]
    values: np.ndarray


async def summed_rows(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    keys: Collection[tuple[int, bytes, int]],
    *,
    dim: int,
) -> Summed:
    """The summed rows of the versions `keys` (ns_id, doc_key, content_version) under
    `model` whose vectors are found."""
    params: dict[str, Any] = {"org_id": org_id, "model": model, "dim": dim}
    sql = _SUMMED_ROWS.replace(
        "{versions_in}",
        _one_of(params, "content_version", {k[2] for k in keys}, "versions", "UInt64"),
    ).replace(
        "{keys_in}",
        _one_of(params, "(ns_id, doc_key, content_version)", keys, "keys", _VERSION_KEY),
    )
    layout = ch_stream.vector_layout(_SUMMED_ROW, dim)
    parts = [got async for got in ch_stream.fixed_rows(client, sql, params, layout)]
    got = np.concatenate(parts) if parts else np.zeros(0, dtype=layout)
    got = got[got["found"].astype(bool)]
    return Summed(
        got["list"].astype(np.int64),
        [
            (int(ns), bytes(k), int(cv))
            for ns, k, cv in zip(got["ns_id"], got["doc_key"], got["content_version"], strict=True)
        ],
        got["vec"].astype(np.int8),
    )


async def namespace_versions(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    ns_ids: Collection[int],
    *,
    limit: int,
    after: SummedVersion | None,
    keys: tuple[int, int] | None = None,
) -> tuple[list[SummedVersion], bool]:
    """The versions of up to `limit` vectors under `model` on the shard of the namespaces
    `ns_ids`, of the documents whose first 8 key bytes run from `keys[0]` to `keys[1]` when
    given, past the version `after`, in `vectors`' key order, each with its vectors in the
    page (`rows`), and whether the page is full: a short page is the last. The last
    version's vectors may go on past the page; the next page starts after it."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "model": model,
        "a_ns": 0 if after is None else after.ns_id,
        "a_doc": bytes(16) if after is None else after.doc_key,
        "a_version": 0 if after is None else after.content_version,
        "limit": limit,
    }
    if keys is not None:
        params |= {"key_lo": keys[0], "key_hi": keys[1]}
    sql = _NAMESPACE_VECTORS.replace("{ns_in}", _one_of(params, "ns_id", ns_ids, "ns", "UInt64"))
    sql = sql.replace("{keys}", "" if keys is None else _KEY_RANGE)
    rows = await client.query_all(sql, params)
    found = [(int(r["ns_id"]), str(r["doc_key_hex"]), int(r["content_version"])) for r in rows]
    versions = [
        SummedVersion(org_id, model, ns_id, bytes.fromhex(doc_key), cv, len(list(chunks)))
        for (ns_id, doc_key, cv), chunks in groupby(found)
    ]
    return versions, len(rows) == limit


__all__ = [
    "SHARD_TABLE",
    "TABLE",
    "GenerationState",
    "ListRows",
    "MidNode",
    "OrgState",
    "Pair",
    "RangeRows",
    "Summed",
    "TopNode",
    "code_row",
    "delta_rows",
    "drop_every",
    "drop_generation",
    "drop_levels",
    "drop_model",
    "drop_moved",
    "drop_namespace_model",
    "drop_orgs",
    "drop_other",
    "drop_relisted",
    "drop_restored",
    "drop_restored_namespaces",
    "drop_versions",
    "filled_lists",
    "forget_namespaces",
    "generation_range",
    "heads_in",
    "held_lists",
    "holders",
    "insert",
    "leaves",
    "list_rows",
    "namespace_versions",
    "org_rows_by_ns",
    "present",
    "range_rows",
    "ranges",
    "record_row",
    "relisted_left",
    "slice_rows",
    "state",
    "subtracted",
    "summed_rows",
    "tree_rows",
]
