"""The statements of the term statistics rollup
(docs/architecture/content-shards.md#term-statistics): on each content shard, the pages of
the terms `term_changes` holds by hour, with their counts, and the carry and drop of an
hour read; on the cell's ClickHouse, the rows of `loom.content_term_stats`, which the
refresh writes and the lexical leg's planner reads.

A shard's statements go through its `ch.ContentShardClient`; the cell's through the cell's
client."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from clickhouse_connect.driver.external import ExternalData

from server.core import ch, ch_params, governance_journal
from server.knowledge.domain.content_postings import CORPUS_TERM
from server.knowledge.store.content_postings import stats_sql

TABLE = "loom.content_term_stats"

# A changed term of a namespace: (org_id, ns_id, term), the order `term_changes` keeps.
Key = tuple[int, int, int]
# Before every key: org ids start at 1.
START: Key = (0, 0, 0)

# -- the shard's changes ------------------------------------------------------------------

# Each hour of `term_changes` that ended at least `settle` seconds ago by the shard's clock,
# the one a row's hour is set by, with its partition, oldest first. A walk's rest carried on
# is a second past the hour it left, in a partition of its own that sorts after it.
_HOURS = """
SELECT _partition_id AS partition, min(hour) AS start
FROM term_changes
WHERE hour < toStartOfHour(now() - toIntervalSecond({settle:UInt32}))
GROUP BY partition
ORDER BY start
"""
# The hour's changed keys after a key, at most a page of them: the shard picks them, so no
# list of terms is bound.
_KEYS = """
SELECT DISTINCT org_id, ns_id, term FROM term_changes
WHERE _partition_id = {partition:String}
  AND (org_id, ns_id, term) > ({org_id:UInt64}, {ns_id:UInt64}, {term:UInt64})
ORDER BY org_id, ns_id, term
LIMIT {page:UInt32}
"""
# A page of keys (`paged` 1), plus the corpus row of each namespace whose keys in the page
# leave it out (`paged` 0), so every write of a slice's terms moves its stamp. Each row
# carries its namespace's names while its `placement` row is `active` with its org, and
# empty names otherwise. Its counts are those `term_df` sums, zero for a term the slice no
# longer counts. The second branch takes its column names from the first: an alias `term`
# there would shadow the column its `min(term)` reads.
PAGE_SQL = f"""
WITH keys AS ({_KEYS}),
wanted AS (
    SELECT org_id, ns_id, term, 1 AS paged FROM keys
    UNION ALL
    SELECT org_id, ns_id, toUInt64({CORPUS_TERM}), 0 FROM keys
    GROUP BY org_id, ns_id HAVING min(term) > {CORPUS_TERM}
)
SELECT w.org_id AS org_id, w.ns_id AS ns_id, w.term AS term, w.paged AS paged,
    p.org AS org, p.namespace AS namespace,
    s.chunks AS chunks, s.postings AS postings, s.crossings AS crossings
FROM wanted AS w
LEFT JOIN (
    SELECT org_id, ns_id, org, namespace FROM placement FINAL
    WHERE (org_id, ns_id) IN (SELECT org_id, ns_id FROM keys)
      AND state = 'active' AND org != ''
) AS p ON p.org_id = w.org_id AND p.ns_id = w.ns_id
LEFT JOIN (
    {stats_sql("(org_id, ns_id, term) IN (SELECT org_id, ns_id, term FROM wanted)")}
) AS s ON s.org_id = w.org_id AND s.ns_id = w.ns_id AND s.term = w.term
ORDER BY org_id, ns_id, term
SETTINGS join_use_nulls = 0
"""
# The namespaces of the hour's keys after one key up to another whose `placement` row is no
# longer `active` with its org.
_LEFT = """
SELECT org_id, ns_id FROM placement FINAL
WHERE (org_id, ns_id) IN (
    SELECT org_id, ns_id FROM term_changes
    WHERE _partition_id = {partition:String}
      AND (org_id, ns_id, term) > ({org_id:UInt64}, {ns_id:UInt64}, {term:UInt64})
      AND (org_id, ns_id, term) <= ({last_org_id:UInt64}, {last_ns_id:UInt64}, {last:UInt64})
)
  AND NOT (state = 'active' AND org != '')
"""
# The hour's keys after one key, into the partition one second on, which the next turn reads
# first.
_CARRY_REST = """
INSERT INTO term_changes (org_id, ns_id, term, hour)
SELECT org_id, ns_id, term, hour + 1 FROM term_changes
WHERE _partition_id = {partition:String}
  AND (org_id, ns_id, term) > ({org_id:UInt64}, {ns_id:UInt64}, {term:UInt64})
"""
# The hour's keys of `orgs` up to one key, into the current hour, as if they changed now.
_CARRY_ORGS = """
INSERT INTO term_changes (org_id, ns_id, term, hour)
SELECT org_id, ns_id, term, toStartOfHour(now()) FROM term_changes
WHERE _partition_id = {partition:String} AND org_id IN {orgs:Array(UInt64)}
  AND (org_id, ns_id, term) <= ({org_id:UInt64}, {ns_id:UInt64}, {term:UInt64})
"""
_DROP = "ALTER TABLE term_changes DROP PARTITION ID {partition:String}"
# A page of one namespace's terms from a term on, with their counts as `term_df` sums them:
# a restored namespace's rollup, refreshed whole before it serves.
NAMESPACE_PAGE_SQL = f"""
SELECT org_id, ns_id, term, chunks, postings, crossings FROM (
    {stats_sql("org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND term >= {start:UInt64}")}
)
ORDER BY term
LIMIT {{page:UInt32}}
"""


@dataclass(frozen=True)
class Hour:
    """An hour of `term_changes`: its partition and its start."""

    partition: str
    hour: datetime


def _key_params(key: Key) -> dict[str, int]:
    return {"org_id": key[0], "ns_id": key[1], "term": key[2]}


async def settled_hours(c: ch.ContentShardClient, settle_s: float) -> list[Hour]:
    """The hours of the shard's changes that ended at least `settle_s` seconds ago,
    oldest first."""
    rows = await c.query_all(_HOURS, {"settle": round(settle_s)})
    return [Hour(str(r["partition"]), r["start"]) for r in rows]


async def page(c: ch.ContentShardClient, hour: Hour, after: Key, size: int) -> list[dict[str, Any]]:
    """The next page of `hour`'s keys after `after`, at most `size` of them, with the corpus
    rows of their namespaces, in key order (`PAGE_SQL`)."""
    return await c.query_all(
        PAGE_SQL, {"partition": hour.partition, "page": size, **_key_params(after)}
    )


async def left_active(
    c: ch.ContentShardClient, hour: Hour, after: Key, last: Key
) -> set[tuple[int, int]]:
    """The (org_id, ns_id) of the namespaces of `hour`'s keys after `after` up to `last`
    whose `placement` row is no longer `active` with its org."""
    params = {
        "partition": hour.partition,
        **_key_params(after),
        "last_org_id": last[0],
        "last_ns_id": last[1],
        "last": last[2],
    }
    rows = await c.query_all(_LEFT, params)
    return {(int(r["org_id"]), int(r["ns_id"])) for r in rows}


async def carry(
    c: ch.ContentShardClient, hour: Hour, after: Key, orgs: Sequence[int], *, rest: bool
) -> None:
    """Carry on what `hour` still owes: its keys after `after`, when `rest`, into the
    partition one second on, and those of `orgs` up to `after` into the current hour."""
    if rest:
        await c.execute(_CARRY_REST, {"partition": hour.partition, **_key_params(after)})
    for part in ch_params.chunks(sorted(orgs)):
        await c.execute(
            _CARRY_ORGS, {"partition": hour.partition, "orgs": part, **_key_params(after)}
        )


async def namespace_page(
    c: ch.ContentShardClient, org_id: int, ns_id: int, start: int, size: int
) -> list[dict[str, Any]]:
    """The next page of a namespace's terms from term `start` on, at most `size` of them,
    with their counts, in term order (`NAMESPACE_PAGE_SQL`)."""
    return await c.query_all(
        NAMESPACE_PAGE_SQL, {"org_id": org_id, "ns_id": ns_id, "start": start, "page": size}
    )


async def drop_hour(c: ch.ContentShardClient, hour: Hour) -> None:
    """Drop `hour`'s changes once the cell holds their counts or they are carried on: a
    queue's done rows."""
    with governance_journal.not_journalled("store.settled"):
        await c.execute(_DROP, {"partition": hour.partition})


# -- the cell's rollup --------------------------------------------------------------------


async def write(rows: Sequence[Mapping[str, Any]], *, client: ch.CHClient | None = None) -> None:
    """Rows of `loom.content_term_stats`, which replace the rows of their keys: one insert,
    so a reader sees all of them or none."""
    await (client or ch.get_client()).insert(TABLE, [dict(r) for r in rows])


_TAKE_BACK = (
    f"DELETE FROM {TABLE} "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND shard = {shard:UInt64}"
)


async def take_back(
    org: str, org_id: int, ns_id: int, shard: int, *, client: ch.CHClient | None = None
) -> None:
    """Delete the rows of a slice of `org` whose namespace left `active` while a refresh
    wrote it."""
    params = {"org_id": org_id, "ns_id": ns_id, "shard": shard}
    with governance_journal.not_journalled("knowledge.content_term_stats"):
        await ch.mutate_org([org], _TAKE_BACK, params, client=client)


# A scope's rows of its query terms: the scope's slices travel as an external table, since a
# whole org can hold more than a parameter carries. FINAL leaves out a deleted row.
_SCOPE = f"""
SELECT ns_id, shard, term, chunks, postings, crossings,
    toUnixTimestamp64Milli(refreshed) AS refreshed_ms
FROM {TABLE} FINAL
WHERE org_id = {{org_id:UInt64}} AND term IN {{terms:Array(UInt64)}}
  AND (ns_id, shard) IN (SELECT ns_id, shard FROM slices)
LIMIT {{limit:UInt64}}
"""


async def scope_rows(
    org_id: int,
    slices: Sequence[tuple[int, int]],
    terms: Sequence[int],
    *,
    client: ch.CHClient | None = None,
) -> list[dict[str, Any]]:
    """The rows of `terms` in each (ns_id, shard) slice of `slices` of org `org_id`: one
    statement, read in key order."""
    data = "".join(f"{ns}\t{shard}\n" for ns, shard in slices).encode()
    return await (client or ch.get_client()).query_all(
        _SCOPE,
        {"org_id": org_id, "terms": list(terms), "limit": len(slices) * len(terms)},
        external_data=ExternalData(
            file_name="slices",
            data=data,
            fmt="TabSeparated",
            structure=["ns_id UInt64", "shard UInt64"],
        ),
    )
