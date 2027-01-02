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
repository", whatever the namespace: the namespaces and the repositories the reader
reaches bound the live runs a read holds, and its tier on each run is applied after.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.core.ch_params import chunks, none_of, one_of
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
    # The line `summary` was stored with (migration 466).
    "item_set_id",
    "kept_person",
    "subagent",
    "first_seen",
    "last_seen",
)
# The rows one overlap statement returns for one slice of its bound list, the most recently
# seen first: a cut leaves out the slice's keys seen least recently, and is reported.
OVERLAP_ROWS = 5_000  # not a setting: bounds the hook path's read
# The keys run.get lists for one run, the most recently seen first.
RUN_INTENTS_LIMIT = 500  # not a setting: run.get's bound

# Another run's rows on the bound keys, of the live runs the caller is shown: active in
# their live state and active within `live_s`, and of a namespace of `nss` or held by the
# presence arm (`PresenceArm`, as the board's live set holds it), so a run it is not shown
# takes no row under the limit. A row only a read of the code index writes counts only
# for a caller who reads the repository's code index (`indexed`). The live set is read by
# `run_state`'s key from the runs that hold rows on these keys, not from `run_state` by
# repository: another run's radius rows are keyed by the calling file's repository, which
# can be a group member other than the repository that run works in. `namespace` and
# `run_id` are the same in every version, so they sit in PREWHERE under FINAL; `status`,
# `presence`, `repo_id` and `last_activity_at` change.
# A key's `summary` is that of its row seen last, not `anyLast`: a key reported on two days
# sits in two partitions that never merge, and unmerged rows come in no fixed order. Its
# line is that row's too: one aggregate over the three, so they never come from two rows.
_OVERLAP_SQL = """
WITH argMax((summary, item_set_id, kept_person), last_seen) AS o_line
SELECT repo_id, path, symbol, namespace, run_id, kind, source,
       o_line.1 AS o_summary, o_line.2 AS o_item_set_id, o_line.3 AS o_kept_person,
       max(last_seen) AS seen_last
FROM loom.run_intents
PREWHERE {arm}
WHERE NOT (namespace = {{ns:String}} AND run_id = {{rid:String}})
  AND ({{indexed:Bool}} OR NOT {from_code_index})
  AND (namespace, run_id) IN (
      SELECT namespace, run_id FROM loom.run_state FINAL
      PREWHERE org = {{org:String}} AND (namespace, run_id) IN (
          SELECT DISTINCT namespace, run_id FROM loom.run_intents PREWHERE {arm})
      WHERE status = 'active'
        AND last_activity_at >= now64(3) - toIntervalSecond({{live_s:UInt32}})
        AND ({shown}{presence_arm}))
GROUP BY repo_id, path, symbol, namespace, run_id, kind, source
ORDER BY seen_last DESC, repo_id, path, symbol, namespace, run_id, kind, source
LIMIT {limit}
"""
# The namespaces one page of the live namespaces' read returns, by name.
LIVE_NAMESPACES_PAGE = 512  # not a setting: bounds one statement of the hook path's read
# A page of the namespaces after `after`, but those bound as `unlisted`, of the live runs
# other than the call's that hold rows on the bound keys, by name, each with the
# repositories of its live runs that chose presence: the caller's reach on these decides
# which runs the overlap read holds (`run_intent._shown`).
_LIVE_NAMESPACES_SQL = """
SELECT namespace, groupUniqArrayIf(repo_id, presence = 'on') AS presence_repos
FROM loom.run_state FINAL
PREWHERE org = {{org:String}} AND namespace > {{after:String}} AND {outside}
     AND NOT (namespace = {{ns:String}} AND run_id = {{rid:String}})
     AND (namespace, run_id) IN (
         SELECT DISTINCT namespace, run_id FROM loom.run_intents PREWHERE {arm})
WHERE status = 'active'
  AND last_activity_at >= now64(3) - toIntervalSecond({{live_s:UInt32}})
GROUP BY namespace
ORDER BY namespace
LIMIT {limit}
"""
# Files: the exact (repo_id, path) pairs the call's rows hold, never every bound path in
# every bound repository, whose rows could never meet the call's.
_BY_FILE = "org = {org:String} AND (repo_id, path) IN {files:Array(Tuple(String, String))}"
# Unresolved symbols: path '' holds a symbol no code index placed in a file. A run's
# symbol rows are all in its own repository, and a symbol meets only in the same one, so
# a group member's rows are never read to share this statement's limit.
_BY_SYMBOL = (
    "org = {org:String} AND repo_id = {repo_id:String} "
    "AND path = '' AND symbol IN {symbols:Array(String)}"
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

# The keys one contested statement returns: a statement that returns this many was cut.
CONTESTED_ROWS = 5_000  # not a setting: bounds the board's read, as OVERLAP_ROWS does
# One row a run: a slice of runs holds fewer than this (about 2,500 of the shortest ids
# and repository ids in 64 KiB), so a slice is never cut short.
PATH_COUNT_ROWS = 10_000  # not a setting: derived from FIELD_BYTES, one row a run
PATH_SAMPLE = 10  # not a setting: the files a listed run names
# The board's live runs: in the bound repositories, active, and of a namespace the call
# reads, or (the presence arm, only while presence is not off) of another namespace with
# presence on and activity within `live_s` that the caller is shown (`PresenceArm`).
# Status, repository, presence and activity are a row's newest, so they apply after FINAL.
_LIVE_WHERE = """WHERE repo_id IN {{repo_ids:Array(String)}} AND status = 'active'
      AND (has({{nss:Array(String)}}, namespace){presence_arm})"""
_PRESENCE_ARM = """
           OR (presence = 'on'
               AND last_activity_at >= now64(3) - toIntervalSecond({{live_s:UInt32}})
               AND {outside}
               AND (has({{arm_repos:Array(String)}}, repo_id) OR {seen}))"""
# The live set itself, inline in each statement: it can hold more pairs than one bound
# field, and a count of the runs on a key needs all of it at once, so it is never bound.
_LIVE_PAIRS = """(SELECT namespace, run_id FROM loom.run_state FINAL
      PREWHERE org = {{org:String}} {live_where})"""
# The oldest start in the live set: every intent row of a live run was written after it
# began, so no row before it is read, and the day partitions before it are skipped. With
# no live run it is now, and no part is read (`min` over no row would be the epoch).
_LIVE_SINCE = """(SELECT ifNull(minOrNull(started_at), now64(3)) FROM loom.run_state FINAL
      PREWHERE org = {{org:String}} {live_where})"""
# A row only a read of the code index writes (`intents.from_code_index`): it counts only
# in a repository whose code index the caller reads.
_FROM_CODE_INDEX = "(kind = 'radius' OR (kind = 'symbol' AND path != ''))"
# The keys two live runs or more hold, one of them a listed run, each with every live
# run's row on it: files (any row with a path) and symbols (symbol rows). No FINAL: the
# grouped columns are the key, so the count of runs is exact over unmerged rows.
_CONTESTED_SQL = """
SELECT repo_id, {key} AS k, groupUniqArray((namespace, run_id, kind, {other})) AS hits
FROM loom.run_intents
PREWHERE org = {{org:String}} AND repo_id IN {{repo_ids:Array(String)}}
     AND last_seen >= {live_since}
WHERE (namespace, run_id) IN {live_pairs} AND {arm}
  AND (has({{indexed:Array(String)}}, repo_id) OR NOT {from_code_index})
GROUP BY repo_id, {key}
HAVING uniqExact(namespace, run_id) >= 2 AND countIf({listed}) > 0
LIMIT {limit}
"""
# Each listed run's count of files in its own repository and a sample of them, from its
# path rows: a run that reported files in another repository too counts only its own.
_PATH_COUNTS_SQL = f"""
SELECT namespace, run_id, uniqExact(path) AS n, groupUniqArray({PATH_SAMPLE})(path) AS sample
FROM loom.run_intents
PREWHERE org = {{org:String}} AND repo_id IN {{repo_ids:Array(String)}}
     AND last_seen >= {{since:DateTime64(3)}}
WHERE (namespace, run_id, repo_id) IN {{runs:Array(Tuple(String, String, String))}}
  AND kind = 'path'
GROUP BY namespace, run_id
LIMIT {PATH_COUNT_ROWS}
"""


class PresenceArm(NamedTuple):
    """The runs of another namespace than the call's that the board's live set holds,
    active with presence on and recent activity: in a repository of `repo_ids`, those of
    any namespace but `exclude_nss`; in any repository, those of `nss`."""

    repo_ids: Sequence[str]
    exclude_nss: Sequence[str]
    nss: Sequence[str]


def _contested_sql(axis: str, presence_arm: str, listed: str) -> str:
    """The contested statement of `axis` (`path` or `symbol`), with the live set's
    presence arm `presence_arm` (none when it is '') and the term that holds for a listed
    run's row, `listed`."""
    where = _LIVE_WHERE.format(presence_arm=presence_arm)
    live = {"live_where": where}
    key, other, arm = (
        ("path", "symbol", "path != ''")
        if axis == "path"
        else ("symbol", "path", "kind = 'symbol' AND symbol != ''")
    )
    return _CONTESTED_SQL.format(
        key=key,
        other=other,
        arm=arm,
        from_code_index=_FROM_CODE_INDEX,
        listed=listed,
        live_since=_LIVE_SINCE.format(**live),
        live_pairs=_LIVE_PAIRS.format(**live),
        limit=CONTESTED_ROWS,
    )


def _presence_terms(presence: PresenceArm | None) -> tuple[str, dict[str, Any]]:
    """The live set's presence arm of `presence` ('' for None) and its parameters: each
    list binds in as many as it needs."""
    if presence is None:
        return "", {}
    outside, outside_params = none_of("namespace", list(presence.exclude_nss), "unlisted")
    seen, seen_params = one_of("namespace", list(presence.nss), "seen")
    arm = _PRESENCE_ARM.format(outside=outside, seen=seen)
    return arm, {**outside_params, **seen_params, "arm_repos": list(presence.repo_ids)}


def _board_terms(
    listed: Sequence[tuple[str, str]], presence: PresenceArm | None
) -> tuple[str, str, dict[str, Any]]:
    """The presence arm of `presence` ('' for None), the term that holds for a run of
    `listed`, and their parameters: each list binds in as many as it needs."""
    held, params = one_of("(namespace, run_id)", list(listed), "listed", of="Tuple(String, String)")
    arm, arm_params = _presence_terms(presence)
    return arm, held, {**params, **arm_params}


def _overlap_sql(arm: str, shown: str, presence_arm: str) -> str:
    """The overlap statement on the keys `arm` binds, over the live runs of the namespaces
    `shown` holds and those `presence_arm` holds."""
    return _OVERLAP_SQL.format(
        arm=arm,
        shown=shown,
        presence_arm=presence_arm,
        from_code_index=_FROM_CODE_INDEX,
        limit=OVERLAP_ROWS,
    )


async def insert(ch: Any, rows: Sequence[RunIntentRow]) -> None:
    """Write intent rows, answered once they are readable: the overlap read that follows
    reads them."""
    if rows:
        await ch.insert(
            "loom.run_intents", [dict(r) for r in rows], settings=batched_insert_settings()
        )


async def live_namespaces(
    ch: Any,
    org: str,
    repo_id: str,
    files: Sequence[tuple[str, str]],
    symbols: Sequence[str],
    *,
    ns: str,
    run_id: str,
    exclude_nss: Sequence[str],
    live_s: int = 3600,
) -> dict[str, list[str]]:
    """The namespaces, but `exclude_nss`, of the live runs other than run `(ns, run_id)`
    that hold rows on the keys `overlap_hits` reads, by name, each with the repositories
    of its live runs that chose presence, sorted: every one, a page of
    `LIVE_NAMESPACES_PAGE` at a time until a page is short. The file and symbol reads run
    concurrently, each binding its list a slice at a time. `exclude_nss` binds in as many
    parameters as it needs (`none_of`)."""
    outside, params = none_of("namespace", list(exclude_nss), "unlisted")
    base = {"org": org, "ns": ns, "rid": run_id, "live_s": live_s, **params}
    by_file = [(_live_namespaces_sql(_BY_FILE, outside), {"files": part}) for part in chunks(files)]
    by_symbol = [
        (_live_namespaces_sql(_BY_SYMBOL, outside), {"repo_id": repo_id, "symbols": part})
        for part in chunks(symbols)
    ]

    async def every_page(reads: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for sql, bound in reads:
            after = ""
            while True:
                page = await ch.query_all(sql, base | bound | {"after": after})
                rows += page
                if len(page) < LIVE_NAMESPACES_PAGE:
                    break
                after = str(page[-1]["namespace"])
        return rows

    found: dict[str, set[str]] = {}
    for rows in await asyncio.gather(every_page(by_file), every_page(by_symbol)):
        for row in rows:
            found.setdefault(str(row["namespace"]), set()).update(map(str, row["presence_repos"]))
    return {name: sorted(repos) for name, repos in sorted(found.items())}


def _live_namespaces_sql(arm: str, outside: str) -> str:
    """A page of the live namespaces' statement on the keys `arm` binds, but those
    `outside` leaves out."""
    return _LIVE_NAMESPACES_SQL.format(arm=arm, outside=outside, limit=LIVE_NAMESPACES_PAGE)


async def overlap_hits(
    ch: Any,
    org: str,
    repo_id: str,
    files: Sequence[tuple[str, str]],
    symbols: Sequence[str],
    *,
    ns: str,
    run_id: str,
    nss: Sequence[str],
    presence: PresenceArm | None,
    indexed: bool,
    live_s: int = 3600,
) -> tuple[list[dict[str, Any]], bool]:
    """The rows on `files` (`(repo_id, path)` pairs) and on the unresolved `symbols` of
    the run's repository `repo_id` of the live runs other than run `(ns, run_id)` that are
    of a namespace of `nss` or that `presence` holds (none for None), one row a key, and
    whether a slice of a statement reached its `OVERLAP_ROWS`. Unless `indexed`, a row only
    a read of the code index writes is left out before the limit. The two statements run
    concurrently, each binding its list a slice at a time: every row is grouped by a key
    that holds its sliced value. `nss` binds in as many parameters as it needs."""
    shown, shown_params = one_of("namespace", list(nss), "nss")
    arm, arm_params = _presence_terms(presence)
    base = {
        "org": org,
        "ns": ns,
        "rid": run_id,
        "live_s": live_s,
        "indexed": indexed,
        **shown_params,
        **arm_params,
    }
    (by_file, files_cut), (by_symbol, symbols_cut) = await asyncio.gather(
        _sliced(ch, _overlap_sql(_BY_FILE, shown, arm), base, "files", files),
        _sliced(
            ch,
            _overlap_sql(_BY_SYMBOL, shown, arm),
            base | {"repo_id": repo_id},
            "symbols",
            symbols,
        ),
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


async def contested(
    ch: Any,
    org: str,
    repo_ids: Sequence[str],
    nss: Sequence[str],
    *,
    listed: Sequence[tuple[str, str]],
    indexed: Sequence[str],
    presence: PresenceArm | None,
    live_within_s: int = 3600,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """The files and the symbols of `repo_ids` that two live runs or more hold, one of
    them a run of `listed` (`(namespace, run_id)`), each with its `hits`, every live run's
    `(namespace, run_id, kind, symbol)` on a file and `(namespace, run_id, kind, path)` on
    a symbol, and the causes of a cut. A live run is active, of a namespace of `nss` or,
    with `presence`, one its arm holds with presence on and activity within
    `live_within_s`. A row only a read of the code index writes counts only in a
    repository of `indexed`. The two statements run concurrently, each holding the live
    set as a subquery; a statement that returns `CONTESTED_ROWS` keys adds
    `contested_paths_cut` or `contested_symbols_cut`."""
    arm, held, bound = _board_terms(listed, presence)
    params = {
        "org": org,
        "repo_ids": list(repo_ids),
        "nss": list(nss),
        "indexed": list(indexed),
        "live_s": live_within_s,
        **bound,
    }
    paths, symbols = await asyncio.gather(
        ch.query_all(_contested_sql("path", arm, held), params),
        ch.query_all(_contested_sql("symbol", arm, held), params),
    )
    causes = [
        cause
        for cause, rows in (("contested_paths_cut", paths), ("contested_symbols_cut", symbols))
        if len(rows) >= CONTESTED_ROWS
    ]
    return list(paths), list(symbols), causes


async def path_counts(
    ch: Any, org: str, runs: Sequence[tuple[str, str, str]], *, since: datetime
) -> list[dict[str, Any]]:
    """Each run of `runs` (`(namespace, run_id, repo_id)`) that reported files in its
    repository `repo_id` since `since`: how many (`n`) and up to `PATH_SAMPLE` of them
    (`sample`). The runs are bound a slice at a time, and each row depends on one run;
    their repositories, at most one a run, bind whole for the key prefix."""
    repo_ids = sorted({repo_id for _, _, repo_id in runs})
    return await query_all_sliced(
        ch,
        _PATH_COUNTS_SQL,
        {"org": org, "repo_ids": repo_ids, "runs": list(runs), "since": since},
        "runs",
    )
