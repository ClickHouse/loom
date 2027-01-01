"""A content slice's vector leg measured on its shard, for the content scale ladder's hosted
rungs (`bench/content_scale_hosted.py`), where a slice is too large for the offline rig
(`content_scale_rig`) to hold.

The lists are the slice's own, as its writer trained them: the newest complete
generation's fine centres with each one's coarse list, its coarse centres, and each fine
list's code rows. The truth is the exact int8 top 10 of each query over the rows a reader
reads, scored as the recall check scores it (the int8 dot product times the scale, equal
scores by key): one statement scans the slice's `vectors` once for a batch of queries and
keeps each query's best `depth` rows with their code rows' lists and group indexes
(`top_rows`), and a reader's top 10 is the first 10 of those its bitmap holds, the bitmap
the server's own (`vector_codes.readable_sql`). The queries go to the statement as a table
in the request's body, so no form field and no query log holds them, and the scan reads
around the search service's cache, as the recall check's truth does. A reader of share f
needs about 10 / f rows ranked, so one ranking deep enough for the narrowest reader serves
every draw. The records are then the rig's (`content_scale_rig.probe_records`): a query
probes the fine lists under its best coarse lists, as many as `content_probe_table` names,
best centre first, and after each list probed records its recall and the rows scanned, cut
where the mean recall reaches `REACH`. A query's probe order does not depend on the reader,
so one order serves every draw (`orders`).

Before a slice is read, its writer's training is let settle: no training running, none
due at the rows the slice holds, and the earlier generations' code rows deleted
(`settled`). Every statement runs on the shard's search service but the waits, which read
the writer's.
"""

from __future__ import annotations

import asyncio
import functools
import math
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from clickhouse_connect.driver.external import ExternalData

from bench import content_scale_gates as gates
from bench import content_scale_rig as rig
from server.core import ch, content_directory
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.vector_lists import COARSE, UNTRAINED, Generation
from server.knowledge.store import vector_codes as store
from server.settings import settings
from server.settings.catalog import parse_probe_table

REACH = 0.99  # the records stop where the mean recall over the queries reaches it
# Truth statement memory: each query is a constant, so a block holds its vectors and one
# score per query per row (about 50 MiB a stream). Each of the `TRUTH_THREADS` streams keeps
# up to 2 x depth tuples (about 160 B) per query before it sorts, so batch x depth x
# `TRUTH_THREADS` <= `KEPT_ROWS` holds ranking state near 2 GiB: 10 queries a batch at the
# narrowest filtered reader's depth.
TRUTH_QUERIES = 32
KEPT_ROWS = 6_400_000
DEPTH_SLACK = 4  # a reader of share f is ranked 4 x 10 / f rows deep
TRUTH_THREADS = 16
# The bound of a statement that reads a slice's rows whole, a truth batch, a list count or
# a table's live rows, where the read class's is 30 s: a full batch over the largest H1
# slice, about 2.6 x 10^8 rows, scores some 10^10 pairs of a row and a query.
SCAN_S = 6 * 3600.0
SETTLE_POLL_S = 30.0


@dataclass(frozen=True)
class Ranked:
    """A query's best rows, best first: their scores and their code rows' lists and group
    indexes in the generation read, as arrays, since a narrow reader's ranking runs to tens
    of thousands of rows a query."""

    scores: np.ndarray  # float32
    lists: np.ndarray  # uint32
    groups: np.ndarray  # uint32


@dataclass(frozen=True)
class Lists:
    """A slice's lists in one generation: its fine centres, its coarse centres, each fine
    centre's coarse list as an index into them, and each fine list's code rows."""

    generation: Generation
    centres: vector_lists.Centres
    coarse: vector_lists.Centres
    parents: np.ndarray  # int64, one a fine centre
    rows: Mapping[int, int]

    @property
    def total(self) -> int:
        return sum(self.rows.values())

    @functools.cached_property
    def sizes(self) -> np.ndarray:
        """Each fine list's code rows, in the centres' order."""
        return np.asarray([self.rows.get(int(x), 0) for x in self.centres.lists], dtype=np.float64)

    @functools.cached_property
    def position(self) -> dict[int, int]:
        """Each fine list's place in the centres' order, by its id."""
        return {int(x): i for i, x in enumerate(self.centres.lists)}


def depth_for(share: float) -> int:
    """The rows ranked for a reader of `share` to find its top 10 among them."""
    return max(rig.TOP, math.ceil(DEPTH_SLACK * rig.TOP / share))


def _slice(org_id: int, ns_id: int, model: str) -> dict[str, Any]:
    return {"org_id": org_id, "ns_id": ns_id, "model": model}


_WHERE = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}"
# The queries of a truth statement, sent as a table in the request's body.
_QUERIES = ["i UInt32", "v Array(Float32)"]


def top_rows_sql(n: int) -> str:
    """The statement ranking each of `n` queries' best `depth` rows of the slice, with their
    code rows' list and group index in generation [first, last]."""
    scores = ", ".join(
        f"dotProduct(vector, (SELECT v FROM ladder_queries WHERE i = {i})) * scale"
        for i in range(n)
    )
    ranked = (
        "SELECT qi, tupleElement(r, 2) AS doc_key, tupleElement(r, 3) AS content_version, "
        "tupleElement(r, 4) AS chunk, -tupleElement(r, 1) AS score FROM "
        "(SELECT qi, groupArraySorted({depth:UInt32})((-score, doc_key, content_version, "
        "chunk)) AS best FROM (SELECT doc_key, content_version, chunk, "
        f"arrayJoin(arrayZip(range({n}), [{scores}])) AS s, "
        "tupleElement(s, 1) AS qi, tupleElement(s, 2) AS score "
        f"FROM vectors WHERE {_WHERE}) GROUP BY qi) ARRAY JOIN best AS r"
    )
    return (
        "/* content:ladder_top_rows */ SELECT t.qi AS qi, t.score AS score, c.list AS list, "
        f"c.group_index AS group_index FROM vector_codes AS c INNER JOIN ({ranked}) "
        "AS t ON c.doc_key = t.doc_key AND c.content_version = t.content_version "
        "AND c.chunk = t.chunk WHERE c.org_id = {org_id:UInt64} AND c.ns_id = {ns_id:UInt64} "
        "AND c.model = {model:String} AND c.list BETWEEN {first:UInt32} AND {last:UInt32} "
        "ORDER BY qi, score DESC, t.doc_key, t.content_version, t.chunk "
        "LIMIT 1 BY qi, t.doc_key, t.content_version, t.chunk"
    )


_LIST_ROWS = (
    "/* content:ladder_list_rows */ SELECT list, count() AS rows FROM vector_codes "
    f"WHERE {_WHERE} AND list BETWEEN {{first:UInt32}} AND {{last:UInt32}} GROUP BY list"
)

_PARTS = (
    "/* content:ladder_parts */ SELECT count() AS parts FROM system.parts "
    "WHERE database = currentDatabase() AND table = 'vector_codes' AND active "
    "AND partition_id = toString({ns_id:UInt64} % 64)"
)


def _bytes_sql(table: str) -> str:
    """The slice's live rows in `table`, and their compressed bytes: per active part of its
    partition, the part's compressed bytes times the share of its rows that are the slice's
    and live. A lightweight delete, such as the one that drops a retrained slice's earlier
    code rows, masks rows that its parts still count until they merge."""
    return (
        "/* content:ladder_bytes */ SELECT toInt64(sum(c.n)) AS rows, "
        "toInt64(round(sum(c.n * p.bytes / p.rows))) AS bytes "
        f"FROM (SELECT _part AS part, count() AS n FROM {table} "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "AND _partition_id = toString({ns_id:UInt64} % 64) GROUP BY part) AS c "
        "INNER JOIN (SELECT name AS part, rows, data_compressed_bytes AS bytes "
        "FROM system.parts WHERE database = currentDatabase() AND table = {table:String} "
        "AND active AND rows > 0) AS p USING part"
    )


def query_table(queries: np.ndarray) -> ExternalData:
    """`queries` as the truth statement's table: each one's place in the batch and its
    values, as text that reads back as the same float32 values."""
    data = "".join(
        f"{i}\t[{','.join(map(repr, q.tolist()))}]\n"
        for i, q in enumerate(np.asarray(queries, dtype=np.float32))
    )
    return ExternalData(
        file_name="ladder_queries", data=data.encode(), fmt="TabSeparated", structure=_QUERIES
    )


async def top_rows(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    lists: Lists,
    queries: np.ndarray,
    depth: int,
) -> list[Ranked]:
    """Each query's best `depth` rows of the slice, best first, in batches of at most
    `TRUTH_QUERIES` queries whose rows ranked over the statement's streams stay within
    `KEPT_ROWS`, each statement bounded by `SCAN_S`. RuntimeError when a ranked row has no
    code row in the lists' generation: the slice's training has not settled."""
    org_id, ns_id, model = entry.org_id, entry.ns_id, entry.models[0]
    first, last = store.generation_range(lists.generation.generation)
    batch = max(1, min(TRUTH_QUERIES, KEPT_ROWS // (TRUTH_THREADS * depth)))
    params = {**_slice(org_id, ns_id, model), "depth": depth, "first": first, "last": last}
    run = {**store.TRUTH_READ, "max_threads": TRUTH_THREADS}
    out: list[Ranked] = []
    for start in range(0, len(queries), batch):
        part = queries[start : start + batch]
        with ch.statement_timeout(SCAN_S):
            rows = await client.query_all(
                top_rows_sql(len(part)),
                params,
                settings=run,
                external_data=query_table(part),
            )
        found: list[list[tuple[float, int, int]]] = [[] for _ in part]
        for r in rows:
            found[int(r["qi"])].append((float(r["score"]), int(r["list"]), int(r["group_index"])))
        out += [_ranked(f) for f in found]
    short = [i for i, r in enumerate(out) if len(r.lists) < min(depth, lists.total)]
    if short:
        raise RuntimeError(f"queries {short[:5]} ranked rows with no code row in the generation")
    return out


def _ranked(rows: Sequence[tuple[float, int, int]]) -> Ranked:
    scores, lists, groups = zip(*rows, strict=True) if rows else ((), (), ())
    return Ranked(
        np.asarray(scores, dtype=np.float32),
        np.asarray(lists, dtype=np.uint32),
        np.asarray(groups, dtype=np.uint32),
    )


async def readable_groups(
    client: ch.ContentShardClient, org_id: int, ns_id: int, scope: AccessScope
) -> frozenset[int]:
    """The group indexes `scope` reads in the slice, by the server's bitmap."""
    params: dict[str, Any] = {"org_id": org_id}
    [item] = store.readable_sql(params, scope, [ns_id])
    [row] = await client.query_all(f"WITH {item} SELECT bitmapToArray(_r0) AS groups", params)
    return frozenset(int(g) for g in row["groups"])


def readable_top(ranked: Ranked, groups: Collection[int] | None) -> np.ndarray | None:
    """The places in a query's ranking of its first 10 rows that `groups` reads (None: every
    row); None when fewer are ranked and the ranking was cut, so the truth lies deeper."""
    if groups is None:
        found = np.arange(min(rig.TOP, len(ranked.lists)))
    else:
        found = np.flatnonzero(np.isin(ranked.groups, list(groups)))[: rig.TOP]
    return found if len(found) == rig.TOP else None


async def list_rows(
    client: ch.ContentShardClient, org_id: int, ns_id: int, model: str, generation: int
) -> dict[int, int]:
    """Each list's code rows in `generation`, the rows a probe of it scans."""
    first, last = store.generation_range(generation)
    params = {**_slice(org_id, ns_id, model), "first": first, "last": last}
    with ch.statement_timeout(SCAN_S):
        rows = await client.query_all(_LIST_ROWS, params)
    return {int(r["list"]): int(r["rows"]) for r in rows}


async def lists_of(
    client: ch.ContentShardClient, org_id: int, ns_id: int, model: str, generation: Generation
) -> Lists:
    g = generation.generation
    fine = await store.centres(client, org_id, ns_id, model, g)
    coarse = await store.centres(client, org_id, ns_id, model, g, level=COARSE)
    layout = await store.layout(client, org_id, ns_id, model, g)
    parent = dict(zip(layout.fine.tolist(), layout.parents.tolist(), strict=True))
    wanted = np.asarray([parent[int(x)] for x in fine.lists], dtype=np.uint32)
    if not np.isin(wanted, coarse.lists).all():
        raise RuntimeError(f"slice {ns_id}'s fine centres name a coarse list it does not hold")
    parents = np.searchsorted(coarse.lists, wanted).astype(np.int64)
    rows = await list_rows(client, org_id, ns_id, model, g)
    return Lists(generation, fine, coarse, parents, rows)


def orders(lists: Lists, queries: np.ndarray) -> list[np.ndarray]:
    """Each query's probe order over the slice's lists, as the candidate statement probes
    them: the same for every reader, so one serves every draw."""
    coarse = parse_probe_table(settings.content_probe_table).coarse
    return rig.probe_orders(
        lists.centres.vectors, queries, lists.parents, lists.coarse.vectors, coarse
    )


def records(
    lists: Lists,
    probe_orders: Sequence[np.ndarray],
    ranked: Sequence[Ranked],
    groups: Collection[int] | None,
) -> np.ndarray | None:
    """The IVF records of a reader reading `groups` (None: every row), from each query's
    probe order (`orders`) and `ranked` rows; None when a query's top 10 lies past them."""
    truth = []
    for r in ranked:
        top = readable_top(r, groups)
        if top is None:
            return None
        truth.append(np.asarray([lists.position[int(x)] for x in r.lists[top]], dtype=np.int64))
    return rig.probe_records(probe_orders, lists.sizes, truth, reach=REACH)


async def settled(
    client: ch.ContentShardClient, org_id: int, ns_id: int, model: str, wait_s: float
) -> Generation:
    """The slice's newest complete generation once its training has settled: no training
    running, none due at the rows its generation holds, and no code rows of another
    generation, which a training deletes last. RuntimeError past `wait_s`."""
    deadline = time.monotonic() + wait_s
    while True:
        found = await store.generations(client, org_id, ns_id)
        coded = await store.slice_rows(client, org_id, ns_id)
        done = vector_lists.newest_complete(found, model)
        current = UNTRAINED if done is None else done.generation
        due = vector_lists.due(
            coded.get((model, current), 0),
            done,
            exhaustive_rows=settings.content_exhaustive_rows,
            growth=settings.content_retrain_growth,
        )
        running = vector_lists.training(found, model) is not None
        stale = any(m == model and g != current for m, g in coded)
        if done is not None and not due and not running and not stale:
            return done
        if done is None and not due:
            raise RuntimeError(f"slice {ns_id} is below the exhaustive threshold: it has no lists")
        if time.monotonic() > deadline:
            raise RuntimeError(f"slice {ns_id}'s training did not settle in {wait_s:.0f} s")
        await asyncio.sleep(SETTLE_POLL_S)


async def parts(client: ch.ContentShardClient, ns_id: int) -> int:
    """The active parts of the code rows' partition that holds slice `ns_id`."""
    [row] = await client.query_all(_PARTS, {"ns_id": ns_id})
    return int(row["parts"])


async def table_bytes(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    tables: Sequence[str] = gates.BYTES_TABLES,
) -> dict[str, dict[str, int]]:
    """Each of `tables`' live rows of slice `ns_id` and their compressed bytes
    (`_bytes_sql`)."""
    out = {}
    for table in tables:
        params = {"org_id": org_id, "ns_id": ns_id, "table": table}
        with ch.statement_timeout(SCAN_S):
            [row] = await client.query_all(_bytes_sql(table), params)
        out[table] = {"bytes": int(row["bytes"]), "rows": int(row["rows"])}
    return out
