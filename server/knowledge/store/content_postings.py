"""The statements on a content shard's `postings`, `term_df` and recount marks
(docs/architecture/content-shards.md#postings-and-term-counts). The rows are built in
`server.knowledge.domain.content_postings`.

Every statement goes through the shard's `ch.ContentShardClient`, which sends it with the
decision settings and under sequential consistency."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core import bm25, ch
from server.knowledge.domain.content_postings import Hit, Posting, TermCount, TermRange

# The `pass_marks` pass of the daily recount's mark.
RECOUNT = "recount"


async def insert_postings(c: ch.ContentShardClient, rows: Sequence[Posting]) -> None:
    await c.insert("postings", [r._asdict() for r in rows])


async def insert_term_counts(
    c: ch.ContentShardClient, rows: Sequence[TermCount], token: str
) -> None:
    """One `term_df` delta under its deduplication token (`content_postings.dedup_token`): a
    retry within the table's deduplication window adds nothing."""
    await c.insert(
        "term_df", [r._asdict() for r in rows], settings={"insert_deduplication_token": token}
    )


async def mark_recount(
    c: ch.ContentShardClient, *, org_id: int, ns_id: int, org: str, namespace: str
) -> None:
    """Mark a namespace for the daily recount of its `term_df`: a writer that recovers from
    a crash or an `outcome_unknown` batch, an erasure step that retries, and an erasure that
    writes heads with no count correction call it, since a delta retried past the
    deduplication window, or never sent, leaves the counts off. A caller marks after the
    last attempt of the write it covers: a pass that read before an attempt landed, and
    wrote after it, would clear a mark written before it."""
    await c.insert(
        "pass_marks",
        [{"org_id": org_id, "ns_id": ns_id, "pass": RECOUNT, "org": org, "namespace": namespace}],
    )


@dataclass(frozen=True)
class Mark:
    """A namespace's recount mark as read, with its `ins_time` (epoch milliseconds)."""

    org_id: int
    ns_id: int
    org: str
    namespace: str
    marked_ms: int


async def marks(c: ch.ContentShardClient) -> list[Mark]:
    """The namespaces of the shard marked for the recount."""
    rows = await c.query_all(
        "SELECT org_id, ns_id, org, namespace, toUnixTimestamp64Milli(ins_time) AS marked_ms "
        "FROM pass_marks FINAL WHERE pass = {pass:String} AND cleared = 0 "
        "ORDER BY org_id, ns_id",
        {"pass": RECOUNT},
    )
    return [
        Mark(
            int(r["org_id"]),
            int(r["ns_id"]),
            str(r["org"]),
            str(r["namespace"]),
            int(r["marked_ms"]),
        )
        for r in rows
    ]


async def clear_mark(c: ch.ContentShardClient, mark: Mark) -> None:
    """Clear `mark` with a row of the same key and `ins_time`: of two equal versions the one
    inserted last wins, so this one hides the mark read, and a mark written since, whose
    `ins_time` is later, stays."""
    await c.insert(
        "pass_marks",
        [
            {
                "org_id": mark.org_id,
                "ns_id": mark.ns_id,
                "pass": RECOUNT,
                "cleared": 1,
                "org": mark.org,
                "namespace": mark.namespace,
                "ins_time": datetime.fromtimestamp(mark.marked_ms // 1000, UTC)
                + timedelta(milliseconds=mark.marked_ms % 1000),
            }
        ],
    )


async def now_ms(c: ch.ContentShardClient) -> int:
    """The shard's clock, epoch milliseconds: the clock `ins_time` is stamped by."""
    row = await c.query_one("SELECT toUnixTimestamp64Milli(now64(3)) AS now")
    return int(row["now"]) if row else 0


# A namespace's live versions, each with the index of its newest head's access group on its
# writer bucket and whether it carries no label restriction. A group with no `access_groups`
# row is no namespace-wide group: `found` is 0.
_LIVE = """
    live AS (
        SELECT h.doc_key AS doc_key, h.content_version AS content_version,
            g.group_index AS group_index, g.found AS found, h.label_set_id = 0 AS plain
        FROM (
            SELECT doc_key, content_version,
                argMax(state, head_version) AS state,
                argMax(access_group, head_version) AS access_group,
                argMax(writer_bucket, head_version) AS writer_bucket,
                argMax(label_set_id, head_version) AS label_set_id
            FROM heads
            WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
            GROUP BY doc_key, content_version
            HAVING state = 'live'
        ) AS h
        LEFT JOIN (
            SELECT access_group, bucket, argMax(group_index, ins_time) AS group_index,
                toUInt8(1) AS found
            FROM access_groups
            WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
            GROUP BY access_group, bucket
        ) AS g ON h.access_group = g.access_group AND h.writer_bucket = g.bucket
    )"""

# The postings of live versions, one row a (term, bucket, chunk) whatever the group indexes
# it sits under, and whether it counts: a visible chunk of a version with no label
# restriction under its head's group, a group the namespace's principal 0 bitmaps hold.
_COUNTED = """
    counted_postings AS (
        SELECT p.term AS term, p.bucket AS bucket, p.doc_key AS doc_key,
            p.content_version AS content_version, p.chunk AS chunk,
            any(p.chunk_length) AS chunk_length,
            max(l.plain AND l.found AND p.hidden = 0 AND p.group_index = l.group_index
                AND bitmapContains(wide, p.group_index)) AS counted
        FROM postings AS p
        INNER JOIN live AS l ON p.doc_key = l.doc_key AND p.content_version = l.content_version
        WHERE p.org_id = {org_id:UInt64} AND p.ns_id = {ns_id:UInt64}
        GROUP BY term, bucket, doc_key, content_version, chunk
    )"""

# What `term_df` should hold for the namespace, as the writers' deltas build it
# (`content_postings.term_counts`), against what it holds: the corrections, one row a (term,
# bucket) that differs. The principal of all zero bytes holds a source's namespace-wide
# groups.
RECOUNT_SQL = (
    """
WITH
    (SELECT groupBitmapMergeState(groups) FROM access_principal_groups
     WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
       AND principal = toFixedString('', 16)) AS wide,"""
    + _LIVE
    + ","
    + _COUNTED
    + """,
    want AS (
        SELECT term, bucket, toInt64(countIf(counted)) AS chunks, toInt64(count()) AS postings
        FROM counted_postings
        GROUP BY term, bucket
        UNION ALL
        SELECT toUInt64(0) AS term, toUInt8(0) AS bucket, toInt64(count()) AS chunks,
            toInt64(sum(chunk_length)) AS postings
        FROM (
            SELECT doc_key, content_version, chunk, any(chunk_length) AS chunk_length
            FROM counted_postings
            WHERE counted
            GROUP BY doc_key, content_version, chunk
        )
    ),
    have AS (
        SELECT term, bucket, sum(chunks) AS chunks, sum(postings) AS postings
        FROM term_df
        WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
        GROUP BY term, bucket
    )
SELECT term, bucket, w.chunks - h.chunks AS d_chunks, w.postings - h.postings AS d_postings
FROM want AS w
FULL OUTER JOIN have AS h USING (term, bucket)
WHERE d_chunks != 0 OR d_postings != 0
ORDER BY term, bucket
"""
)


async def recount(c: ch.ContentShardClient, org_id: int, ns_id: int) -> list[TermCount]:
    """The corrections that bring the namespace's `term_df` to a count of the postings of
    its live versions; none when it holds that."""
    rows = await c.query_all(RECOUNT_SQL, {"org_id": org_id, "ns_id": ns_id})
    return [
        TermCount(
            org_id,
            ns_id,
            int(r["term"]),
            int(r["bucket"]),
            int(r["d_chunks"]),
            int(r["d_postings"]),
        )
        for r in rows
    ]


# Each row's counts weighed by a hash of its key and summed modulo 2^64: a merge leaves the
# sum as it is, and an insert of counts that are not zero changes it.
_FINGERPRINT_SQL = """
SELECT sum(toUInt64(chunks) * cityHash64(term, bucket))
    + sum(toUInt64(postings) * cityHash64(term, bucket, 1)) AS fingerprint
FROM term_df
WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
"""


async def fingerprint(c: ch.ContentShardClient, org_id: int, ns_id: int) -> int:
    """A sum over the namespace's `term_df` that changes when any count is inserted."""
    row = await c.query_one(_FINGERPRINT_SQL, {"org_id": org_id, "ns_id": ns_id})
    return int(row["fingerprint"]) if row else 0


async def heads_since(c: ch.ContentShardClient, org_id: int, ns_id: int, since_ms: int) -> int:
    """The namespace's head rows inserted at or after `since_ms` (epoch milliseconds)."""
    row = await c.query_one(
        "SELECT count() AS n FROM heads WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND ins_time >= fromUnixTimestamp64Milli({since:Int64})",
        {"org_id": org_id, "ns_id": ns_id, "since": since_ms},
    )
    return int(row["n"]) if row else 0


# -- statistics ---------------------------------------------------------------------------

STATS_SQL = """
SELECT ns_id, term, bucket, sum(chunks) AS chunks, sum(postings) AS postings
FROM term_df
WHERE org_id = {org_id:UInt64} AND ns_id IN {ns_ids:Array(UInt64)}
  AND term IN {terms:Array(UInt64)}
GROUP BY ns_id, term, bucket
"""


async def term_rows(
    c: ch.ContentShardClient, org_id: int, ns_ids: Sequence[int], terms: Sequence[int]
) -> list[dict[str, Any]]:
    """`term_df`'s summed rows of `terms` (the corpus term among them) in `ns_ids`: one
    statement on the shard for every namespace it holds."""
    return await c.query_all(
        STATS_SQL, {"org_id": org_id, "ns_ids": list(ns_ids), "terms": list(terms)}
    )


# -- the lexical leg ----------------------------------------------------------------------


def readable_groups(groups: Mapping[int, Sequence[int]]) -> tuple[str, dict[str, Any]]:
    """The leg's test of a posting's group index against the caller's readable group indexes
    of each namespace, as a bitmap: SQL over `ns_id` and `group_index`, and its parameters.
    A namespace not in `groups` reads nothing."""
    arms: list[str] = []
    params: dict[str, Any] = {}
    for i, (ns, indexes) in enumerate(sorted(groups.items())):
        params[f"rn{i}"], params[f"rg{i}"] = ns, sorted(indexes)
        arms.append(
            f"ns_id = {{rn{i}:UInt64}}, "
            f"bitmapContains(bitmapBuild({{rg{i}:Array(UInt32)}}), group_index)"
        )
    if not arms:
        return "0", params
    return f"multiIf({', '.join(arms)}, 0)", params


def leg_sql(
    org_id: int,
    ranges: Sequence[TermRange],
    idfs: Mapping[int, float],
    avgdl: float,
    readable: tuple[str, Mapping[str, Any]],
    keep: int,
) -> tuple[str, dict[str, Any]]:
    """The lexical leg's statement: one key range a (namespace, term) (`TermRange`), each
    posting kept only when `readable` (SQL over `ns_id` and `group_index`, with its
    parameters) admits its group, scored by BM25 with the summed statistics, the best `keep`
    chunk versions a group index. A chunk under two group indexes after a permission change
    is two rows with one score."""
    test, test_params = readable
    params: dict[str, Any] = {
        "org_id": org_id,
        "terms": list(idfs),
        "idfs": [float(v) for v in idfs.values()],
        "avgdl": float(avgdl) or 1.0,
        "keep": keep,
        **test_params,
    }
    clauses: list[str] = []
    for i, r in enumerate(ranges):
        params[f"n{i}"], params[f"t{i}"], params[f"b{i}"] = r.ns_id, r.term, r.last_bucket
        head = f"ns_id = {{n{i}:UInt64}} AND term = {{t{i}:UInt64}}"
        if r.cutoff is None:
            clauses.append(f"({head} AND bucket <= {{b{i}:UInt8}})")
        else:
            params[f"k{i}"] = r.cutoff.hex()
            clauses.append(
                f"({head} AND (bucket < {{b{i}:UInt8}} OR (bucket = {{b{i}:UInt8}} "
                f"AND doc_key <= toFixedString(unhex({{k{i}:String}}), 16))))"
            )
    idf = "transform(term, {terms:Array(UInt64)}, {idfs:Array(Float64)}, toFloat64(0))"
    score = bm25.bm25_term_sql("term_count", idf, dl="chunk_length", avgdl="{avgdl:Float64}")
    sql = f"""
SELECT ns_id, doc_key, content_version, chunk, group_index,
    any(hidden) AS hidden, any(hidden_passage) AS hidden_passage, sum({score}) AS score
FROM postings
WHERE org_id = {{org_id:UInt64}} AND ({" OR ".join(clauses) or "0"}) AND {test}
GROUP BY ns_id, doc_key, content_version, chunk, group_index
ORDER BY score DESC, ns_id, doc_key, content_version, chunk, group_index
LIMIT {{keep:UInt32}}
"""
    return sql, params


async def leg(c: ch.ContentShardClient, sql: str, params: Mapping[str, Any]) -> list[Hit]:
    """Run a leg statement `leg_sql` built."""
    rows = await c.query_all(sql, dict(params))
    return [
        Hit(
            int(r["ns_id"]),
            bytes(r["doc_key"]),
            int(r["content_version"]),
            int(r["chunk"]),
            int(r["group_index"]),
            int(r["hidden"]),
            int(r["hidden_passage"]),
            float(r["score"]),
        )
        for r in rows
    ]
