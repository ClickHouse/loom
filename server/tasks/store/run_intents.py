"""SQL for `loom.run_intents`: what each run is changing, one row per (run, path, symbol,
source, kind) and principal that reported it.

AggregatingMergeTree on (org, repo_id, path, symbol, namespace, run_id, source, kind,
actor), partitioned by the day of `last_seen` and expiring 30 days after it. A repeated
report merges into its key: `first_seen` keeps the earliest, `last_seen` the latest. Two
principals' reports of one key stay two rows, so a user erasure by `actor` finds every
row a person wrote. Reads group by the key without `actor`, with the columns' own
functions: the table's FINAL written out so the merged values can be read, every
principal's rows of a key read as one. The key leads with `repo_id`: every overlap
question is "the rows on these files" or "the rows of these unresolved symbols of this
repository", whatever the namespace, and the reader's tier is applied after the read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from server.core.ch_params import chunks
from server.core.ch_writes import batched_insert_settings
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
# The rows one overlap statement returns for one slice of its bound list, the most recently
# seen first: a cut leaves out the slice's keys seen least recently, and is reported.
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
# Files: the exact (repo_id, path) pairs the call's rows hold, never every bound path in
# every bound repository, whose rows could never meet the call's.
_BY_FILE = _OVERLAP_SQL.format(
    arm="org = {org:String} AND (repo_id, path) IN {files:Array(Tuple(String, String))}",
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
# One run's keys, the most recently seen first, in one repository or, with no repository
# prefix, in all of them: a key is its repository's, so one path in two repositories is
# two keys.
_FOR_RUN_SQL = """
SELECT repo_id, path, symbol, source, kind,
       min(first_seen) AS seen_first, max(last_seen) AS seen_last
FROM loom.run_intents
PREWHERE org = {{org:String}}{repo}
WHERE namespace = {{ns:String}} AND run_id = {{rid:String}}
GROUP BY repo_id, path, symbol, source, kind
ORDER BY seen_last DESC, repo_id, path, symbol, source, kind
LIMIT {{lim:UInt32}}
"""
_FOR_RUN_IN_REPO = _FOR_RUN_SQL.format(repo=" AND repo_id = {repo_id:String}")
_FOR_RUN_ANY_REPO = _FOR_RUN_SQL.format(repo="")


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
    files: Sequence[tuple[str, str]],
    symbols: Sequence[str],
    *,
    ns: str,
    run_id: str,
    live_s: int = 3600,
) -> tuple[list[dict[str, Any]], bool]:
    """The live runs' rows on `files` (`(repo_id, path)` pairs) and on the unresolved
    `symbols` of the run's repository `repo_id`, other than run `(ns, run_id)`'s, one row
    a key, and whether a slice of a statement reached its `OVERLAP_ROWS`. The two
    statements run concurrently, each binding its list a slice at a time: every row is
    grouped by a key that holds its sliced value."""
    base = {"org": org, "ns": ns, "rid": run_id, "live_s": live_s}
    (by_file, files_cut), (by_symbol, symbols_cut) = await asyncio.gather(
        _sliced(ch, _BY_FILE, base, "files", files),
        _sliced(ch, _BY_SYMBOL, base | {"repo_id": repo_id}, "symbols", symbols),
    )
    return by_file + by_symbol, files_cut or symbols_cut


async def _sliced(
    ch: Any, sql: str, params: dict[str, Any], key: str, values: Sequence[Any]
) -> tuple[list[dict[str, Any]], bool]:
    """`sql` with `values` bound as `key` a slice at a time: every slice's rows, and
    whether one slice reached `OVERLAP_ROWS`. Each slice keeps its own most recently seen
    keys, so a cut is judged per slice, never on the rows of all of them."""
    rows: list[dict[str, Any]] = []
    cut = False
    for part in chunks(values):
        got = await ch.query_all(sql, params | {key: part})
        rows += got
        cut = cut or len(got) >= OVERLAP_ROWS
    return rows, cut


async def for_run(
    ch: Any, org: str, repo_id: str, ns: str, run_id: str, *, limit: int = RUN_INTENTS_LIMIT
) -> list[dict[str, Any]]:
    """Run `(ns, run_id)`'s intents in repository `repo_id`, one row a key with its
    `repo_id`, the most recently seen first: the repository prefix, then the `run_id`
    bloom index. A run's radius rows keyed by a group member's repository are not among
    them. With `repo_id` '' (the run's live state, expired or never written, names no
    repository), its intents in every repository: the bloom index alone skips other
    runs' granules."""
    params = {"org": org, "ns": ns, "rid": run_id, "lim": limit}
    if not repo_id:
        return list(await ch.query_all(_FOR_RUN_ANY_REPO, params))
    return list(await ch.query_all(_FOR_RUN_IN_REPO, params | {"repo_id": repo_id}))
