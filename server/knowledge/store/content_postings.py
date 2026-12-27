"""The statements on a content shard's `postings`, `term_df` and recount marks
(docs/architecture/content-shards.md#postings-and-term-counts). The rows are built in
`server.knowledge.domain.content_postings`.

Every statement goes through the shard's `ch.ContentShardClient`, which sends it with the
decision settings and under sequential consistency."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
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
    """A namespace's recount mark as read: its `ins_time`, and its age by the shard's
    clock."""

    org_id: int
    ns_id: int
    org: str
    namespace: str
    ins_time: datetime
    age_s: int


async def marks(c: ch.ContentShardClient) -> list[Mark]:
    """The namespaces of the shard marked for the recount."""
    rows = await c.query_all(
        "SELECT org_id, ns_id, org, namespace, ins_time, "
        "greatest(dateDiff('second', ins_time, now64(3)), 0) AS age_s "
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
            r["ins_time"],
            int(r["age_s"]),
        )
        for r in rows
    ]


async def clear_mark(c: ch.ContentShardClient, mark: Mark) -> None:
    """Clear `mark` with a row of the same key and `ins_time`: of two equal versions the one
    inserted last wins, so this one hides the mark read, and a mark written since, whose
    `ins_time` is later, stays."""
    row = {
        "org_id": mark.org_id,
        "ns_id": mark.ns_id,
        "pass": RECOUNT,
        "cleared": 1,
        "org": mark.org,
        "namespace": mark.namespace,
        "ins_time": mark.ins_time,
    }
    await c.insert("pass_marks", [row])


# What `term_df` should hold for a term range of the namespace, less what it holds: one row
# a (term, bucket) that differs. A posting counts when its version's newest head is live and
# it carries that head's group index, which leaves out a version's postings under its old
# group until the masking pass deletes them; it counts as a chunk too when the head carries
# no label restriction, its group is one the principal of all zero bytes holds (a
# namespace-wide group) and the chunk has `hidden = 0`. A corpus posting adds its chunk's
# length in place of 1 (`content_postings.term_counts`).
RECOUNT_SQL = """
WITH (
    SELECT groupBitmapMergeState(groups) FROM access_principal_groups
    WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
      AND principal = toFixedString('', 16)
) AS wide
SELECT term, bucket, sum(chunks) AS d_chunks, sum(postings) AS d_postings
FROM (
    SELECT p.term AS term, p.bucket AS bucket,
        toInt64(l.counted AND p.hidden = 0) AS chunks,
        toInt64(if(p.term = 0, if(l.counted AND p.hidden = 0, p.chunk_length, 0), 1)) AS postings
    FROM postings AS p
    INNER JOIN (
        SELECT h.doc_key AS doc_key, h.content_version AS content_version,
            g.group_index AS group_index,
            h.label_set_id = 0 AND bitmapContains(wide, g.group_index) AS counted
        FROM (
            SELECT doc_key, content_version, access_group, writer_bucket, label_set_id
            FROM heads FINAL
            WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND state = 'live'
        ) AS h
        INNER JOIN (
            SELECT access_group, bucket, group_index
            FROM access_groups FINAL
            WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
        ) AS g ON h.access_group = g.access_group AND h.writer_bucket = g.bucket
    ) AS l ON p.doc_key = l.doc_key AND p.content_version = l.content_version
        AND p.group_index = l.group_index
    WHERE p.org_id = {org_id:UInt64} AND p.ns_id = {ns_id:UInt64}
      AND p.term BETWEEN {lo:UInt64} AND {hi:UInt64}
    UNION ALL
    SELECT term, bucket, -chunks, -postings
    FROM term_df
    WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
      AND term BETWEEN {lo:UInt64} AND {hi:UInt64}
)
GROUP BY term, bucket
HAVING d_chunks != 0 OR d_postings != 0
ORDER BY term, bucket
"""
# The recount's joins and its grouping spill to disk past these many bytes, so a statement's
# memory does not grow with the namespace's versions. not a setting: as
# `turn_liveness.GONE_JOIN_SETTINGS`, a bound on one statement
RECOUNT_SETTINGS = {
    "join_algorithm": "grace_hash",
    "max_bytes_in_join": 268435456,
    "max_bytes_before_external_group_by": 268435456,
}
LAST_TERM = (1 << 64) - 1


async def recount(
    c: ch.ContentShardClient, org_id: int, ns_id: int, lo: int = 0, hi: int = LAST_TERM
) -> list[TermCount]:
    """The corrections that bring the namespace's `term_df` rows of terms `lo` to `hi` to a
    count of the postings of its live versions; none when they hold that."""
    rows = await c.query_all(
        RECOUNT_SQL,
        {"org_id": org_id, "ns_id": ns_id, "lo": lo, "hi": hi},
        settings=RECOUNT_SETTINGS,
    )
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


async def postings_count(c: ch.ContentShardClient, org_id: int, ns_id: int) -> int:
    """The namespace's postings as `term_df` counts them, the corpus row aside."""
    row = await c.query_one(
        "SELECT sum(postings) AS n FROM term_df WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND term != 0",
        {"org_id": org_id, "ns_id": ns_id},
    )
    return max(int(row["n"]), 0) if row else 0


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
