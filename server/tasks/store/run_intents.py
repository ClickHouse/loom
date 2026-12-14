"""SQL for `loom.run_intents`: what each run is changing, one row per (run, path, symbol,
source, kind).

AggregatingMergeTree on (org, repo_id, path, symbol, namespace, run_id, source, kind),
partitioned by the day of `last_seen` and expiring 30 days after it. A repeated report
merges into its key: `first_seen` keeps the earliest, `last_seen` the latest. Reads group
by the whole key with the columns' own functions, which is the table's FINAL written out
so the merged values can be read. The key leads with `repo_id`: every overlap question is
"the rows on these paths of these repositories" or "the rows of these unresolved symbols
of this repository", whatever the namespace, and the reader's tier is applied after the
read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from server.core.ch_writes import batched_insert_settings
from server.core.repo_base import query_all_sliced
from server.tasks.store.rows import RunIntentRow

# Every DDL column, in DDL order.
RUN_INTENT_COLUMNS: tuple[str, ...] = (
    "org",
    "repo_id",
    "path",
    "symbol",
    "namespace",
    "run_id",
    "source",
    "kind",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "branch",
    "summary",
    "subagent",
    "first_seen",
    "last_seen",
)
# The rows one overlap statement returns, the most recently seen first: a cut leaves out
# the keys seen least recently, and is reported.
OVERLAP_ROWS = 5_000  # not a setting: bounds the hook path's read
# The keys run.get lists for one run, the most recently seen first.
RUN_INTENTS_LIMIT = 500  # not a setting: run.get's bound

# Another run's rows on the bound keys, of the runs that are live: active in their live
# state and active within `live_s`. The live set is read by `run_state`'s key from the runs
# that hold rows on these keys, not from `run_state` by repository: another run's radius
# rows are keyed by the calling file's repository, which can be a group member other than
# the repository that run works in. `namespace` and `run_id` are the same in every
# version, so they sit in PREWHERE under FINAL; `status` and `last_activity_at` change.
# A key's `summary` is that of its row seen last, not `anyLast`: a key reported on two days
# sits in two partitions that never merge, and unmerged rows come in no fixed order.
_OVERLAP_SQL = """
SELECT repo_id, path, symbol, namespace, run_id, kind, source,
       argMax(summary, last_seen) AS o_summary, max(last_seen) AS seen_last
FROM loom.run_intents
PREWHERE {arm}
WHERE NOT (namespace = {{ns:String}} AND run_id = {{rid:String}})
  AND (namespace, run_id) IN (
      SELECT namespace, run_id FROM loom.run_state FINAL
      PREWHERE org = {{org:String}} AND (namespace, run_id) IN (
          SELECT DISTINCT namespace, run_id FROM loom.run_intents PREWHERE {arm})
      WHERE status = 'active'
        AND last_activity_at >= now64(3) - toIntervalSecond({{live_s:UInt32}}))
GROUP BY repo_id, path, symbol, namespace, run_id, kind, source
ORDER BY seen_last DESC, repo_id, path, symbol, namespace, run_id, kind, source
LIMIT {limit}
"""
_BY_PATH = _OVERLAP_SQL.format(
    arm="org = {org:String} AND repo_id IN {repo_ids:Array(String)} "
    "AND path IN {paths:Array(String)}",
    limit=OVERLAP_ROWS,
)
# Unresolved symbols: path '' holds a symbol no code index placed in a file. A run's
# symbol rows are all in its own repository, and a symbol meets only in the same one, so
# a group member's rows are never read to share this statement's limit.
_BY_SYMBOL = _OVERLAP_SQL.format(
    arm="org = {org:String} AND repo_id = {repo_id:String} "
    "AND path = '' AND symbol IN {symbols:Array(String)}",
    limit=OVERLAP_ROWS,
)


async def insert(ch: Any, rows: Sequence[RunIntentRow]) -> None:
    """Write intent rows, answered once they are readable: the overlap read that follows
    reads them."""
    if rows:
        await ch.insert(
            "loom.run_intents", [dict(r) for r in rows], settings=batched_insert_settings()
        )


async def overlap_hits(
    ch: Any,
    org: str,
    repo_id: str,
    repo_ids: Sequence[str],
    paths: Sequence[str],
    symbols: Sequence[str],
    *,
    ns: str,
    run_id: str,
    live_s: int = 3600,
) -> tuple[list[dict[str, Any]], bool]:
    """The live runs' rows on `paths` of `repo_ids` and on the unresolved `symbols` of the
    run's repository `repo_id`, other than run `(ns, run_id)`'s, one row a key, and whether
    a statement reached its `OVERLAP_ROWS`. The two statements run concurrently, each
    binding its list a slice at a time: every row is grouped by a key that holds its
    sliced value. `repo_ids` is the run's repository and its group's, a handful, and fits
    one field."""
    base = {"org": org, "ns": ns, "rid": run_id, "live_s": live_s}
    by_path, by_symbol = await asyncio.gather(
        query_all_sliced(
            ch, _BY_PATH, base | {"repo_ids": list(repo_ids), "paths": list(paths)}, "paths"
        ),
        query_all_sliced(
            ch, _BY_SYMBOL, base | {"repo_id": repo_id, "symbols": list(symbols)}, "symbols"
        ),
    )
    cut = len(by_path) >= OVERLAP_ROWS or len(by_symbol) >= OVERLAP_ROWS
    return by_path + by_symbol, cut


async def for_run(
    ch: Any, org: str, repo_id: str, ns: str, run_id: str, *, limit: int = RUN_INTENTS_LIMIT
) -> list[dict[str, Any]]:
    """Run `(ns, run_id)`'s intents in repository `repo_id`, one row a key, the most
    recently seen first: the repository prefix, then the `run_id` bloom index. A run's
    radius rows keyed by a group member's repository are not among them."""
    return list(
        await ch.query_all(
            """
            SELECT path, symbol, source, kind,
                   min(first_seen) AS seen_first, max(last_seen) AS seen_last
            FROM loom.run_intents
            PREWHERE org = {org:String} AND repo_id = {repo_id:String}
            WHERE namespace = {ns:String} AND run_id = {rid:String}
            GROUP BY path, symbol, source, kind
            ORDER BY seen_last DESC, path, symbol, source, kind
            LIMIT {lim:UInt32}
            """,
            {"org": org, "repo_id": repo_id, "ns": ns, "rid": run_id, "lim": limit},
        )
    )
