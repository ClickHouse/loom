"""The statements on a content shard's `postings`, `term_df` and recount marks
(docs/architecture/content-shards.md#postings-and-term-counts), and the recount's reads of
the live documents and chunks without a vector its `metering` counts correct. The rows are
built in `server.knowledge.domain.content_postings`.

Every statement goes through the shard's `ch.ContentShardClient`, which sends it with the
decision settings and under sequential consistency."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NamedTuple

from server.core import ch
from server.knowledge.domain.content_batch import POSTINGS_DELETING
from server.knowledge.domain.content_metering import DOCUMENTS
from server.knowledge.domain.content_postings import (
    CORPUS_TERM,
    LAST_TERM,
    Posting,
    TermCount,
    full_keys,
)
from server.knowledge.store import shard_writes
from server.knowledge.store.content_metering import COUNT_HOUR
from server.knowledge.store.content_vectors import LIVE_CHUNKS, LIVE_VERSIONS

# The `pass_marks` passes of the daily recount's marks: its walk of the namespace's term
# counts and live documents, and its count of the namespace's chunks without a vector.
RECOUNT = "recount"
UNEMBEDDED = "unembedded"


async def insert_postings(c: ch.ContentShardClient, rows: Sequence[Posting]) -> None:
    await c.insert("postings", [r._asdict() for r in rows])


async def insert_term_counts(
    c: ch.ContentShardClient, rows: Sequence[TermCount], token: str
) -> None:
    """One `term_df` delta under its deduplication token (`content_postings.dedup_token`): a
    retry within the table's deduplication window adds nothing to `term_df`, nor to the
    `term_changes` its view fills when it lands in the same hour (`shard_writes.insert`)."""
    await shard_writes.insert(c, "term_df", [r._asdict() for r in rows], token)


async def mark_recount(
    c: ch.ContentShardClient, *, org_id: int, ns_id: int, org: str, namespace: str
) -> None:
    """Mark a namespace for the daily recount of its `term_df`, of its live documents and of
    its chunks without a vector, one mark each (`RECOUNT`, `UNEMBEDDED`): a writer that
    recovers from a crash or an `outcome_unknown` batch, one that ends a live version, an
    erasure step that retries, and an erasure that writes heads with no count correction
    call it, since a delta retried past the deduplication window, or never sent, leaves the
    counts off, and the chunks of an ended version that never got a vector keep counting. A
    caller marks after the last attempt of the write it covers: a pass that read before an
    attempt landed, and wrote after it, would clear a mark written before it."""
    names = {"org_id": org_id, "ns_id": ns_id, "org": org, "namespace": namespace}
    await c.insert("pass_marks", [{**names, "pass": p} for p in (RECOUNT, UNEMBEDDED)])


# Of one posting of each version a restore indexes again, those the shard holds under the
# same group index, read only while no daily step is deleting postings.
_HELD_POSTINGS = (
    "/* content:restore_held_postings */ SELECT DISTINCT doc_key8, content_version "
    "FROM postings WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND (term, level, doc_key8, content_version, chunk, group_index) IN "
    "{probes:Array(Tuple(UInt64, UInt16, UInt64, UInt64, UInt32, UInt32))} "
    "AND (SELECT count() FROM pass_sets WHERE org_id = 0 AND ns_id = 0 "
    f"AND kind = '{POSTINGS_DELETING}') = 0"
)


async def held_postings(
    c: ch.ContentShardClient, org_id: int, ns_id: int, probes: Sequence[Mapping[str, Any]]
) -> set[tuple[int, int]]:
    """The (doc_key8, content_version) of each of `probes`, one posting row of a version a
    restore indexes again, that the shard holds; none while a daily step marked its runs
    (`content_batch.POSTINGS_DELETING`), whose deletes may be taking the version's rows."""
    key = ("term", "level", "doc_key8", "content_version", "chunk", "group_index")
    params = {
        "org_id": org_id,
        "ns_id": ns_id,
        "probes": [tuple(p[k] for k in key) for p in probes],
    }
    rows = await c.query_all(_HELD_POSTINGS, params, settings=ch.SHARD_KEYED_READ)
    return {(int(r["doc_key8"]), int(r["content_version"])) for r in rows}


@dataclass(frozen=True)
class Mark:
    """A namespace's recount mark as read: its `ins_time`, and its age by the shard's
    clock."""

    org_id: int
    ns_id: int
    org: str
    namespace: str
    ins_time: datetime
    age_s: int


async def marks(c: ch.ContentShardClient, pass_name: str = RECOUNT) -> list[Mark]:
    """The namespaces of the shard marked for the recount's `pass_name`."""
    rows = await c.query_all(
        "SELECT org_id, ns_id, org, namespace, ins_time, "
        "greatest(dateDiff('second', ins_time, now64(3)), 0) AS age_s "
        "FROM pass_marks FINAL WHERE pass = {pass:String} AND cleared = 0 "
        "ORDER BY org_id, ns_id",
        {"pass": pass_name},
    )
    return [
        Mark(
            int(r["org_id"]),
            int(r["ns_id"]),
            str(r["org"]),
            str(r["namespace"]),
            r["ins_time"],
            int(r["age_s"]),
        )
        for r in rows
    ]


def as_utc(at: datetime) -> datetime:
    """`at` as an aware UTC time: the driver reads a `DateTime64` as a naive UTC wall time,
    and writes a naive one as the process's local time."""
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


async def clear_mark(c: ch.ContentShardClient, mark: Mark, pass_name: str = RECOUNT) -> None:
    """Clear `mark` of `pass_name` with a row of the same key and `ins_time`: of two equal
    versions the one inserted last wins, so this one hides the mark read, and a mark written
    since, whose `ins_time` is later, stays."""
    row = {
        "org_id": mark.org_id,
        "ns_id": mark.ns_id,
        "pass": pass_name,
        "cleared": 1,
        "org": mark.org,
        "namespace": mark.namespace,
        "ins_time": as_utc(mark.ins_time),
    }
    await c.insert("pass_marks", [row])


# A 16-byte `doc_key`'s posting key (`content_postings.doc_key8`): its first 8 bytes,
# big-endian, which `reinterpretAsUInt64` reads little-endian.
DOC_KEY8 = "reinterpretAsUInt64(reverse(substring({}, 1, 8)))"

# The namespace-wide groups: the bitmap of the namespace's principal of all zero bytes.
_WIDE = """
WITH (
    SELECT groupBitmapMergeState(groups) FROM access_principal_groups
    WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
      AND principal = toFixedString('', 16)
) AS wide"""
# Postings `p` joined to the live versions `l` (`_live`, by posting key) count as `term_df`
# counts them: a posting counts when its version's newest head is live and it carries that
# head's group index, which leaves out a version's postings under its old group until the
# masking pass deletes them; it counts as a chunk too when the head carries no label
# restriction, its group is namespace-wide and the chunk has `hidden = 0`. A corpus posting
# adds its chunk's length in place of 1 (`content_postings.term_counts`).
_COUNTS = """
    toInt64(l.counted AND p.hidden = 0) AS chunks,
    toInt64(if(p.term = 0, if(l.counted AND p.hidden = 0, p.chunk_length, 0), 1)) AS postings"""
_JOIN = """p.doc_key8 = l.doc_key8 AND p.content_version = l.content_version
        AND p.group_index = l.group_index"""


def _live(docs: str = "") -> str:
    """The namespace's live versions by posting key, with their group index and whether their
    chunks count; `docs` narrows the heads read (SQL that starts with AND)."""
    return f"""
        SELECT {DOC_KEY8.format("h.doc_key")} AS doc_key8,
            h.content_version AS content_version,
            g.group_index AS group_index,
            h.label_set_id = 0 AND bitmapContains(wide, g.group_index) AS counted
        FROM (
            SELECT doc_key, content_version, access_group, writer_bucket, label_set_id
            FROM heads FINAL
            WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} AND state = 'live'{docs}
        ) AS h
        INNER JOIN (
            SELECT access_group, bucket, group_index
            FROM access_groups FINAL
            WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
        ) AS g ON h.access_group = g.access_group AND h.writer_bucket = g.bucket"""


# What `term_df` should hold for the terms `lo` to `hi` of the namespace but the heavy terms,
# less what it holds: one row a (term, level) that differs. The join reads every live head
# of the namespace, since a range's terms are spread over its documents.
RECOUNT_SQL = f"""{_WIDE}
SELECT term, level, sum(chunks) AS d_chunks, sum(postings) AS d_postings
FROM (
    SELECT p.term AS term, p.level AS level,{_COUNTS}
    FROM postings AS p
    INNER JOIN ({_live()}
    ) AS l ON {_JOIN}
    WHERE p.org_id = {{org_id:UInt64}} AND p.ns_id = {{ns_id:UInt64}}
      AND p.term BETWEEN {{lo:UInt64}} AND {{hi:UInt64}}
      AND p.term NOT IN {{heavy:Array(UInt64)}}
    UNION ALL
    SELECT term, level, -chunks, -postings
    FROM term_df
    WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
      AND term BETWEEN {{lo:UInt64}} AND {{hi:UInt64}}
      AND term NOT IN {{heavy:Array(UInt64)}}
)
GROUP BY term, level
HAVING d_chunks != 0 OR d_postings != 0
ORDER BY term, level
"""
# A heavy term's counts by level from the postings and the live heads of one posting-key
# slice: the postings' slice is a range of their key, and the heads' the range of full keys
# that start with it, so a slice reads its share of either.
_HEADS_SLICE = (
    " AND doc_key BETWEEN toFixedString(unhex({first:String}), 16)"
    " AND toFixedString(unhex({last:String}), 16)"
)
TERM_SQL = f"""{_WIDE}
SELECT level, sum(chunks) AS chunks, sum(postings) AS postings
FROM (
    SELECT p.level AS level,{_COUNTS}
    FROM postings AS p
    INNER JOIN ({_live(_HEADS_SLICE)}
    ) AS l ON {_JOIN}
    WHERE p.org_id = {{org_id:UInt64}} AND p.ns_id = {{ns_id:UInt64}}
      AND p.term = {{term:UInt64}} AND p.doc_key8 BETWEEN {{first8:UInt64}} AND {{last8:UInt64}}
)
GROUP BY level
"""
# The recount's joins and its grouping spill to disk past these many bytes. not a setting:
# as `turn_liveness.GONE_JOIN_SETTINGS`, a bound on one statement
RECOUNT_SETTINGS = {
    "join_algorithm": "grace_hash",
    "max_bytes_in_join": 268435456,
    "max_bytes_before_external_group_by": 268435456,
}


async def recount(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    lo: int = 0,
    hi: int = LAST_TERM,
    heavy: Sequence[int] = (),
) -> list[TermCount]:
    """The corrections that bring the namespace's `term_df` rows of terms `lo` to `hi`, the
    `heavy` terms aside, to a count of the postings of its live versions; none when they
    hold that."""
    rows = await c.query_all(
        RECOUNT_SQL,
        {"org_id": org_id, "ns_id": ns_id, "lo": lo, "hi": hi, "heavy": list(heavy)},
        settings=RECOUNT_SETTINGS,
    )
    return [
        TermCount(
            org_id,
            ns_id,
            int(r["term"]),
            int(r["level"]),
            int(r["d_chunks"]),
            int(r["d_postings"]),
        )
        for r in rows
    ]


Counts = dict[int, tuple[int, int]]


async def term_slice(
    c: ch.ContentShardClient, org_id: int, ns_id: int, term: int, first: int, last: int
) -> Counts:
    """A heavy term's counts by level from the live postings of the documents whose posting
    keys run from `first` to `last`: level -> (chunks, postings)."""
    rows = await c.query_all(
        TERM_SQL,
        {
            "org_id": org_id,
            "ns_id": ns_id,
            "term": term,
            "first8": first,
            "last8": last,
            "first": full_keys(first)[0].hex(),
            "last": full_keys(last)[1].hex(),
        },
        settings=RECOUNT_SETTINGS,
    )
    return {int(r["level"]): (int(r["chunks"]), int(r["postings"])) for r in rows}


async def heavy_term_df(c: ch.ContentShardClient, org_id: int, ns_id: int, term: int) -> Counts:
    """What `term_df` holds of one heavy term, by level: level -> (chunks, postings)."""
    rows = await c.query_all(
        "SELECT level, sum(chunks) AS chunks, sum(postings) AS postings FROM term_df "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND term = {term:UInt64} "
        "GROUP BY level",
        {"org_id": org_id, "ns_id": ns_id, "term": term},
    )
    return {int(r["level"]): (int(r["chunks"]), int(r["postings"])) for r in rows}


@dataclass(frozen=True)
class Plan:
    """What a recount sizes its steps by: the namespace's postings as `term_df` counts them,
    the corpus row aside, and its heavy terms with their postings."""

    postings: int
    heavy: dict[int, int]


# The namespace's postings, its corpus postings (one a chunk, which `term_df` does not count)
# and the terms of more postings than a range holds. Each scalar subquery reads in key order,
# so its grouping holds one term at a time.
PLAN_SQL = """
SELECT
    (SELECT sum(postings) FROM term_df
     WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND term != 0) AS postings,
    (SELECT count() FROM postings
     WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND term = 0) AS corpus,
    (SELECT groupArray((term, n)) FROM (
        SELECT term, sum(postings) AS n FROM term_df
        WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND term != 0
        GROUP BY term
        HAVING n > {range:UInt64}
    )) AS heavy
"""


async def plan(c: ch.ContentShardClient, org_id: int, ns_id: int, range_postings: int) -> Plan:
    """The namespace's `Plan` for ranges of about `range_postings` postings."""
    rows = await c.query_all(
        PLAN_SQL,
        {"org_id": org_id, "ns_id": ns_id, "range": range_postings},
        settings={"optimize_aggregation_in_order": 1},
    )
    if not rows:
        return Plan(0, {})
    row = rows[0]
    heavy = {int(t): int(n) for t, n in row["heavy"]}
    if int(row["corpus"]) > range_postings:
        heavy[CORPUS_TERM] = int(row["corpus"])
    return Plan(max(int(row["postings"]), 0), heavy)


async def now_ms(c: ch.ContentShardClient) -> int:
    """The shard's clock in epoch milliseconds: the clock a head row's `ins_time` is set by."""
    row = await c.query_one("SELECT toUnixTimestamp64Milli(now64(3)) AS ms")
    if row is None:
        raise RuntimeError("the shard returned no time")
    return int(row["ms"])


# Whether a head row of the namespace was inserted after `since`, read by the `ins_time`
# skip index.
WRITTEN_SQL = """
SELECT 1 AS written FROM heads
WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
  AND ins_time > fromUnixTimestamp64Milli({since:Int64})
LIMIT 1
"""


async def written_since(c: ch.ContentShardClient, org_id: int, ns_id: int, since_ms: int) -> bool:
    """Whether a head row of the namespace was inserted after `since_ms` (epoch
    milliseconds, the shard's clock)."""
    row = await c.query_one(WRITTEN_SQL, {"org_id": org_id, "ns_id": ns_id, "since": since_ms})
    return row is not None


# A `metering` running count of a namespace, read by key.
_COUNTED = (
    "(SELECT sum(value) FROM metering WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND hour = {count_hour:DateTime('UTC')} "
    "AND metric = {metric:String}) AS counted"
)
# The namespace's live documents on the shard, beside their running count.
_DOCUMENTS = (
    "/* content:documents_recount */ SELECT (SELECT count() FROM ("
    f"{LIVE_VERSIONS})) AS found, {_COUNTED}"
)
# A namespace's running count of chunks without a vector under the model, and whether any
# of its chunks is queued under the model: two reads by key.
_UNEMBEDDED_STATE = (
    f"/* content:unembedded_state */ SELECT {_COUNTED}, (SELECT count() FROM ("
    "SELECT 1 FROM embed_queue WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND model = {model:String} LIMIT 1)) AS queued"
)
# The namespace's live chunks on the shard without a vector under the model, beside their
# running count, its chunks queued under the model, and the shard's clock as the statement
# starts, in epoch milliseconds (the clock a head row's `ins_time` is set by).
_UNEMBEDDED = (
    f"/* content:unembedded_recount */ SELECT countIf(vec = 0) AS found, {_COUNTED}, "
    "(SELECT count() FROM embed_queue WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND model = {model:String}) AS queued, "
    "toUnixTimestamp64Milli(now64(3)) AS at_ms FROM ("
    "SELECT max(v) AS vec FROM ("
    f"SELECT doc_key, content_version, chunk, 1 AS s, 0 AS v {LIVE_CHUNKS} "
    "UNION ALL SELECT doc_key, content_version, chunk, 0, 1 FROM vectors "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}"
    ") GROUP BY doc_key, content_version, chunk HAVING max(s) = 1)"
)


class Count(NamedTuple):
    """A namespace's count read from its rows, beside its running count in `metering`."""

    found: int
    counted: int


class Unembedded(NamedTuple):
    """A namespace's live chunks without a vector under a model beside their running count,
    its chunks queued under the model, and the shard's clock as the read started, in epoch
    milliseconds."""

    found: int
    counted: int
    queued: int
    at_ms: int


async def documents(c: ch.ContentShardClient, org_id: int, ns_id: int) -> Count:
    """The namespace's live documents on the shard, beside their running count."""
    params = {"org_id": org_id, "ns_id": ns_id, "count_hour": COUNT_HOUR, "metric": DOCUMENTS}
    (r,) = await c.query_all(_DOCUMENTS, params)
    return Count(int(r["found"]), int(r["counted"] or 0))


def _unembedded_params(org_id: int, ns_id: int, model: str, metric: str) -> dict[str, Any]:
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        "model": model,
        "count_hour": COUNT_HOUR,
        "metric": metric,
    }


async def unembedded_state(
    c: ch.ContentShardClient, org_id: int, ns_id: int, model: str, metric: str
) -> tuple[int, bool]:
    """The namespace's running count `metric` of chunks without a vector under `model`, and
    whether any of its chunks is queued under the model."""
    (r,) = await c.query_all(_UNEMBEDDED_STATE, _unembedded_params(org_id, ns_id, model, metric))
    return int(r["counted"] or 0), bool(r["queued"])


async def unembedded(
    c: ch.ContentShardClient, org_id: int, ns_id: int, model: str, metric: str
) -> Unembedded:
    """`_UNEMBEDDED` of the namespace under `model`, `metric` its running count."""
    (r,) = await c.query_all(_UNEMBEDDED, _unembedded_params(org_id, ns_id, model, metric))
    return Unembedded(int(r["found"]), int(r["counted"] or 0), int(r["queued"]), int(r["at_ms"]))


# The keys of `keys` held by a document whose head changed after `since`: its batch may have
# been in flight, its counts in and its head not, when the recount read them.
TOUCHED_SQL = f"""
SELECT DISTINCT term, level FROM postings
WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
  AND (term, level) IN {{keys:Array(Tuple(UInt64, UInt16))}}
  AND doc_key8 IN (
      SELECT {DOC_KEY8.format("doc_key")} FROM heads
      WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
        AND ins_time > fromUnixTimestamp64Milli({{since:Int64}})
  )
"""


async def touched(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    keys: Sequence[tuple[int, int]],
    since_ms: int,
) -> set[tuple[int, int]]:
    """The (term, level) keys of `keys`, one parameter's worth (`ch_params.chunks`), held by a
    document whose head changed after `since_ms` (epoch milliseconds, the shard's clock). The
    caller sends one statement for each chunk, so each can get a bound of its own."""
    rows = await c.query_all(
        TOUCHED_SQL, {"org_id": org_id, "ns_id": ns_id, "keys": list(keys), "since": since_ms}
    )
    return {(int(r["term"]), int(r["level"])) for r in rows}


# -- statistics ---------------------------------------------------------------------------


def stats_sql(where: str) -> str:
    """Each (namespace, term)'s chunks, postings and crossings
    (`content_postings.TermStats`) from its counts by level, of the `term_df` rows `where`
    takes. A level's postings `n` take the running count past a power of two when they set
    a bit higher than any the count before them, `before`, holds: when
    `before < bitXor(before, before + n)`."""
    return f"""
SELECT org_id, ns_id, term, chunks, postings,
    arrayFilter(
        (p, i) -> p.2 < bitXor(p.2, p.2 + p.3) OR i = length(points),
        points,
        arrayEnumerate(points)
    ) AS crossings
FROM (
    SELECT org_id, ns_id, term, sum(level_chunks) AS chunks, sum(level_postings) AS postings,
        arraySort(groupArrayIf((level, level_postings), level_postings > 0)) AS levels,
        arrayMap(
            (l, upto) -> (l.1, upto - l.2, l.2), levels, arrayCumSum(arrayMap(l -> l.2, levels))
        ) AS points
    FROM (
        SELECT org_id, ns_id, term, level,
            sum(chunks) AS level_chunks, sum(postings) AS level_postings
        FROM term_df
        WHERE {where}
        GROUP BY org_id, ns_id, term, level
    )
    GROUP BY org_id, ns_id, term
)
"""
