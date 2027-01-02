"""What every count of served reads over `loom.read_receipts` shares.

A receipt is written for every caller of a receipted op, a person looking at an item in
the dashboard included. A count of what an item was served to leaves those looks out
through these fragments, so every such count agrees on who read and which reads count.
`revision_pairs` and `revision_counts` are the two reads of one item's served receipts,
and `run_tally` joins the run labels of those receipts to the run rows of the namespaces
it is given, as `run_comparison` does for two revisions, by the set of them each label
was served, and `runs_cost` joins the run rows of the two sides to the turns of their
sessions; `broad_readers` counts the readers of every memory key of a namespace, and once
they reach its limit it counts a key only where the request is served a live row at it, and
`row_readers` counts those of each row under some of the keys that the request reads, each
receipt for the row whose version it names. `readers_by_key`
names the readers of some memory keys at one content each for a copy rule's `served_to`
condition, which counts every reader, whichever client made the read. `runs_behind_keys`
counts the runs some memory keys were served to and the grades of the newest of them,
from the run rows of the keys' own namespace. `session_servings` lists the memories one
coding session was served, and `served_counts` counts them for a page of sessions;
where the caller's labels may hide a row, both judge each receipt by the rows of its key
(`_EVERY_ROW_SERVED`), the count in a statement of its own (`judged_served_counts`), and
`served_past_cap` judges whether a session's receipts lie in more namespaces than
`receipt_namespaces` lists.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import label_scope, naming, request_work
from server.core.ch import caller_shaped, statement_ceilings, statement_timeout
from server.core.ch_params import chunks_multi, rendered_width
from server.core.datetimes import as_aware_utc
from server.core.hashing import hash_text
from server.core.label_scope import LabelScope
from server.core.naming import ANONYMOUS_IDS, SENTINEL
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.session_sql import BY_RUN, BY_SESSION, WINDOW, SessionRows, labelled, own, seen
from server.memory.domain.copy_rules import MAX_SERVED_READERS
from server.memory.domain.read_receipts import (
    MEMORY,
    ComparedRuns,
    RevisionCounts,
    RunsCost,
    RunTally,
    ServedPair,
)
from server.memory.domain.session_memory import Serving
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.tasks.domain.revision_comparison import COST_NARROW, TASK_SET_FIELDS
from server.tasks.domain.revision_outcomes import RUNS_NARROW
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL

# Who read, as one value: the user the read ran as, else the token's subject, compared
# in lower case.
READER = "lowerUTF8(if(user_id = '-', actor, user_id))"

# A read a served count takes: one made under no inspecting consumer. A row with no
# consumer counts: the request named none, or the row was stored without the column.
SERVED = "consumer NOT IN {inspectors:Array(String)}"

# One item's range of the primary key, pruned by the window and the monthly partition.
_ITEM = (
    "org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}"
    " AND item_key = {key:String}"
)
_WINDOW = "ts >= {since:DateTime} AND ts < {until:DateTime}"
# An item's receipts grow with every read of it and the window is the caller's, so both
# reads are the caller's to shape: a cap refuses them and says what narrows them.
_NARROW = "a shorter window"

# The receipts of an item's listed pairs that named a run, an MCP session's own run left
# out: the reads `run_tally` takes its labels from.
_RUN_LABELLED = (
    f"{_ITEM} AND {_WINDOW} AND {SERVED}"
    " AND (version, content_sha256) IN {pairs:Array(Tuple(UInt64, String))}"
    " AND run_id != '-' AND NOT match(run_id, {session_form:String})"
)
# Each listed revision's run labels joined to the run rows that hold them in the
# namespaces read. The labels bound the run rows read to the named namespaces' ranges of
# the ledger's key: no statement looks for a label in another namespace. A label no row
# holds joins to `held = 0`. The listed labels are sorted most recently served first.
_RUN_TALLY_SQL = """
    SELECT rev,
           count() AS runs,
           countIf(held = 1) AS readable,
           countIf(held = 0) AS elsewhere,
           countIf(held > 1) AS ambiguous,
           countIf(held = 1 AND grade = 'pass') AS passed,
           countIf(held = 1 AND grade = 'fail') AS failed,
           countIf(held = 1 AND grade NOT IN ('pass', 'fail')) AS ungraded,
           countIf(held = 1 AND run_ns = {ns:String} AND names_key) AS reported,
           countIf(held = 1 AND run_ns = {ns:String} AND NOT names_key) AS retrieved_only,
           countIf(held = 1 AND run_ns != {ns:String}) AS reliance_unknown,
           arrayMap(run -> run.2, groupArraySortedIf({listed:UInt32})(
               (-toInt64(toUnixTimestamp(last_served)), run_id), held = 1)) AS listed
    FROM (
        SELECT rev, run_id, max(ts) AS last_served
        FROM (
            SELECT ts, run_id,
                   {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                                (version, content_sha256))] AS rev
            FROM loom.read_receipts
            WHERE {run_labelled}
        )
        GROUP BY rev, run_id
    ) AS served
    LEFT JOIN (
        SELECT run_id, count() AS held, any(namespace) AS run_ns, any(grade) AS grade,
               any(has(memories_used, {key:String})) AS names_key
        FROM loom.agent_runs FINAL
        WHERE org = {org:String} AND namespace IN {nss:Array(String)}
          AND run_id IN (SELECT run_id FROM loom.read_receipts WHERE {run_labelled})
        GROUP BY run_id
    ) AS stored USING (run_id)
    GROUP BY rev
""".replace("{run_labelled}", _RUN_LABELLED)


def _each_field(fragment: str, between: str) -> str:
    """`fragment` once for each run field a comparison reads, the field's name in place
    of `{f}`, joined by `between`."""
    return between.join(fragment.replace("{f}", field) for field in TASK_SET_FIELDS)


# The run labels of two revisions' receipts, each with the set of the two it was served:
# 1 the first alone, 2 the second alone, 3 both.
_SERVED_SETS = """
                SELECT run_id, groupBitOr(rev) AS served
                FROM (
                    SELECT run_id,
                           {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                                        (version, content_sha256))] AS rev
                    FROM loom.read_receipts
                    WHERE {run_labelled}
                )
                GROUP BY run_id
"""
# Whether a run row is inside the task set, over the row's four fields by name.
_IN_TASK_SET = _each_field(
    "(empty({set_{f}:Array(String)}) OR has({set_{f}:Array(String)}, {f}))", " AND "
)

# The run labels of two revisions' receipts by the set of them each label was served,
# joined to the run rows that hold them in the namespaces read as `_RUN_TALLY_SQL` joins
# them. A side is the labels one row holds inside the task set: an empty list of a field
# takes every value, and an empty string in one takes the rows that hold none. Each
# field's values are counted whole, so the listed counts are exact and two sides' sets
# of values compare as sets. `runs_digest` is an XOR of a hash of each label of a side's
# runs, fixed in size and the same in any order: `_RUNS_COST_SQL` returns the same value
# when it held the same runs on the side.
_RUN_COMPARISON_SQL = (
    """
    SELECT served, labels, elsewhere, ambiguous, outside, runs, runs_digest, passed, failed,
           ungraded, reported, retrieved_only, reliance_unknown, untimed, durations,
           {listed_values}
    FROM (
        SELECT served,
               count() AS labels,
               countIf(held = 0) AS elsewhere,
               countIf(held > 1) AS ambiguous,
               countIf(held = 1 AND NOT in_task_set) AS outside,
               countIf(side) AS runs,
               groupBitXorIf(sipHash64(run_id), side) AS runs_digest,
               countIf(side AND grade = 'pass') AS passed,
               countIf(side AND grade = 'fail') AS failed,
               countIf(side AND grade NOT IN ('pass', 'fail')) AS ungraded,
               countIf(side AND run_ns = {ns:String} AND names_key) AS reported,
               countIf(side AND run_ns = {ns:String} AND NOT names_key) AS retrieved_only,
               countIf(side AND run_ns != {ns:String}) AS reliance_unknown,
               countIf(side AND duration_ms = 0) AS untimed,
               quantilesExactIf(0.5, 0.9)(duration_ms, side AND duration_ms > 0) AS durations,
               {value_counts}
        FROM (
            SELECT served, run_id, held, run_ns, grade, names_key, duration_ms, {fields},
                   {in_task_set} AS in_task_set,
                   held = 1 AND in_task_set AS side
            FROM ({served_sets}) AS labelled
            LEFT JOIN (
                SELECT run_id, count() AS held, any(namespace) AS run_ns, any(grade) AS grade,
                       any(has(memories_used, {key:String})) AS names_key,
                       any(duration_ms) AS duration_ms,
                       {stored_fields}
                FROM loom.agent_runs FINAL
                WHERE org = {org:String} AND namespace IN {nss:Array(String)}
                  AND run_id IN (SELECT run_id FROM loom.read_receipts WHERE {run_labelled})
                GROUP BY run_id
            ) AS stored USING (run_id)
        )
        GROUP BY served
    )
    """.replace(
        "{listed_values}",
        _each_field(
            "arraySlice(arraySort(v -> (-toInt64(v.2), v.1),"
            " arrayZip({f}_counts.1, {f}_counts.2)), 1, {listed:UInt32}) AS {f}_top,\n"
            "           runs - arraySum(v -> v.2, {f}_top) AS {f}_other,\n"
            "           anyIf({f}_counts.1, served = 1) OVER ()"
            " != anyIf({f}_counts.1, served = 2) OVER () AS {f}_differs",
            ",\n           ",
        ),
    )
    .replace(
        "{value_counts}",
        _each_field("sumMapIf([{f}], [toUInt64(1)], side) AS {f}_counts", ",\n               "),
    )
    .replace("{fields}", _each_field("{f}", ", "))
    .replace("{in_task_set}", _IN_TASK_SET)
    .replace("{stored_fields}", _each_field("any(toString({f})) AS {f}", ", "))
    .replace("{served_sets}", _SERVED_SETS)
    .replace("{run_labelled}", _RUN_LABELLED)
)

# The agent execution cost of the runs on the two sides of `_RUN_COMPARISON_SQL`, over
# the run rows it reads: for each side, the runs whose cost is known, with their turns
# and what those cost. A run's cost is the turns of its session, in its namespace, from
# its start to its end, both included. A run has no known cost, and is in no row here,
# when it names no session, has not ended, shares any part of its window with another
# run row read of its namespace and session (a row that has not ended lasts until
# `now`), has no turn in its window, or has a turn with no price. The runs left never
# share a window, so the last of them to start at or before a turn is the one run that
# can hold it: no turn is counted under two runs. The sessions are a prefix of the
# ledger's key, so the turns read are those sessions' alone, and `FINAL` counts a turn
# stored twice once. The read takes those sessions' turns of every month: `turn_at` is
# not in the key, so ClickHouse applies a bound on it after `FINAL`
# (`defer_partition_pruning_after_final`) and skips no part for it, and the span of the
# runs costs one more read of the run rows. `side_digest` is `runs_digest` of
# `_RUN_COMPARISON_SQL` over every run this statement holds on the side, with or without
# a known cost. It is taken through `run`, the reference to `costed` that decides which
# runs are costed: a named subquery is read again at each reference.
_RUNS_COST_SQL = (
    """
    WITH costed AS (
        SELECT served, run_ns, run_id, session_id, started_at,
               assumeNotNull(completed_at) AS ended_at, side_digest
        FROM (
            SELECT served, run_ns, run_id, session_id, started_at, completed_at,
                   held = 1 AND in_task_set AND served != 3 AS side,
                   groupBitXorIf(sipHash64(run_id), side) OVER (PARTITION BY served)
                       AS side_digest,
                   max(toNullable(open_until)) OVER earlier AS earlier_end,
                   min(toNullable(started_at)) OVER later AS later_start
            FROM (
                SELECT run_id, toString(namespace) AS run_ns, session_id, started_at,
                       completed_at,
                       ifNull(completed_at, {now:DateTime64(3)}) AS open_until,
                       count() OVER (PARTITION BY run_id) AS held,
                       {in_task_set} AS in_task_set
                FROM loom.agent_runs FINAL
                WHERE org = {org:String} AND namespace IN {nss:Array(String)}
                  AND run_id IN (SELECT run_id FROM loom.read_receipts WHERE {run_labelled})
            ) AS stored
            INNER JOIN ({served_sets}) AS labelled USING (run_id)
            WINDOW
                earlier AS (PARTITION BY run_ns, session_id ORDER BY started_at, run_id
                            ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),
                later AS (PARTITION BY run_ns, session_id ORDER BY started_at, run_id
                          ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING)
        )
        WHERE side AND trimBoth(session_id) NOT IN {anonymous:Array(String)}
          AND completed_at IS NOT NULL
          AND NOT ifNull(earlier_end >= started_at, false)
          AND NOT ifNull(later_start <= completed_at, false)
    )
    SELECT served, count() AS runs, sum(turns) AS turns, sum(cost) AS cost,
           any(side_digest) AS side_digest
    FROM (
        SELECT run.served AS served, run.run_ns AS run_ns, run.run_id AS run_id,
               any(run.side_digest) AS side_digest,
               count() AS turns, countIf(NOT turn.priced) AS unpriced,
               sum(turn.cost_usd) AS cost
        FROM (
            SELECT toString(namespace) AS run_ns, session_id, turn_at, priced, cost_usd
            FROM loom.agent_turn_usage FINAL
            WHERE org = {org:String}
              AND (namespace, session_id) IN (SELECT run_ns, session_id FROM costed)
        ) AS turn
        ASOF INNER JOIN costed AS run
            ON turn.run_ns = run.run_ns AND turn.session_id = run.session_id
           AND turn.turn_at >= run.started_at
        WHERE turn.turn_at <= run.ended_at
        GROUP BY served, run_ns, run_id
    )
    WHERE unpriced = 0
    GROUP BY served
    """.replace("{in_task_set}", _IN_TASK_SET)
    .replace("{served_sets}", _SERVED_SETS)
    .replace("{run_labelled}", _RUN_LABELLED)
)

# The bounds of each statement of `broad_readers`, which reads every memory receipt a
# namespace wrote in the months of its window, and, when the first returns its limit, every
# memory row under the request's names as well. A statement past either is refused. Past
# the limit the two statements run one after the other: over a namespace at the search
# scope ceiling (1,000,000 rows) with 2,000,000 receipts in the window, they took 555 to
# 683 ms together on clickhouse-local under `max_threads = 8`, the second reading 3,111,078
# rows.
# not a setting: the op's p99 budget is 1,500 ms
BREADTH_MAX_ROWS = 4_000_000
# not a setting: the op's p99 budget is 1,500 ms, and this read is one part of the answer
BREADTH_MAX_SECONDS = 1
# The row bound of `row_readers`, which reads the receipts of the keys `broad_readers`
# named, up to as many as that read may, and the rows, versions and search documents of the
# namespace's names the lookup of those keys takes: at the search scope ceiling, 2,000,000
# receipts beside 1,000,000 rows with their versions and search documents, it read
# 5,010,366 rows in 607 to 660 ms and 74 MB on clickhouse-local under `max_threads = 8`.
# It shares `BREADTH_MAX_SECONDS`.
# not a setting: the op's p99 budget is 1,500 ms
ROWS_MAX_ROWS = 2 * BREADTH_MAX_ROWS

# What a cap says narrows a read made for a copy rule's `served_to` condition.
SERVED_TO_NARROW = "a shorter served_to window or a narrower rule"

# The readers some memory keys were served to since `since`, each key at one content: at
# most one more than a `served_to` condition can ask for, which is enough to decide that
# many readers other than the writer. Each key is a point in the sort key, and the pairs
# keep the answer to one row a pair asked for, whatever else a key was served with.
_READERS_BY_KEY_SQL = f"""
    SELECT item_key, content_sha256,
           groupUniqArray({MAX_SERVED_READERS + 1})({READER}) AS readers
    FROM loom.read_receipts
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND kind = 'memory'
      AND ts >= {{since:DateTime}} AND content_sha256 != ''
      AND item_key IN {{keys:Array(String)}}
      AND (item_key, content_sha256) IN {{pairs:Array(Tuple(String, String))}}
    GROUP BY item_key, content_sha256
"""

# The readers, the sessions and the days of each memory key's recall reads since `since`.
# The (org, namespace, kind) prefix of the sort key bounds the read to the namespace's
# memory receipts, and the monthly partitions to the months of the window. A session is
# one reader's: the same session id under two readers is two. `{kept}` is empty, or
# `_SERVED_KEYS`.
_BROAD_READERS_SQL = """
    SELECT item_key,
           uniqExact({reader}) AS readers,
           uniqExactIf(({reader}, session_id), session_id != '-') AS sessions,
           uniqExact(toDate(ts, 'UTC')) AS days
    FROM loom.read_receipts
    WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'memory'
      AND ts >= {since:DateTime}
      AND operation IN {recall_ops:Array(String)}
      AND {served}{kept}
    GROUP BY item_key
    HAVING readers >= {min_readers:UInt32} OR days >= {min_days:UInt32}
    ORDER BY readers DESC, item_key
    LIMIT {lim:UInt32}
"""

# The keys where the request's label scope admits a live row with a status the caller
# lists. A receipt names the key a row held when it was served, under the row's name: a
# row that carries a removal the caller does not hold, one a labelled rewrite has since
# moved to the derived shadow, or one deleted or given another status since leaves
# receipts of a key the caller is not served under the namespace's name. The rows are read
# by the namespace's names alone, not looked up by the keys the receipts name: that would
# read the window's receipts twice. The statement's bounds count the rows of both reads.
_SERVED_KEYS = """
      AND item_key IN (
          SELECT memory_key FROM loom.memory FINAL
          WHERE org = {org:String} AND /*label*/ AND tombstoned_at IS NULL
            AND status IN {statuses:Array(String)})"""

# The readers, the sessions and the days of the recall reads since `since` of each live row
# under some keys of the namespace whose status is one of `statuses` and that the label
# condition admits. A key is held once by each agent, user and session that wrote it, and a
# receipt names the key and the revision the read held, as `read_receipts` matches two
# receipts: by the content hash where the receipt has one, and by the version of the
# stored row the read held, which for a search hit is the row's search document's
# (`loom.memory_embeddings`), one a metadata copy sets above every version the history
# holds. So a receipt counts for a row when its version is one of the row's versions or
# search documents, or its hash one of the row's versions' hashes: a hit of a shared copy
# and a read of the row and its search document in one op (version 0) are matched by their
# hash alone. Each version and each search document is judged by its own label columns, so
# a row the request does not read, or a version or document that carried a removal the
# caller does not hold, adds none of its readers to a row the request reads under the same
# key, except through a receipt of the same content: two rows of one text under one key are
# one revision to a receipt matched by its hash. A receipt with neither (a passage of a
# row, or a key two rows answered together) names no row. A receipt is filed under an
# ordinary name alone, so the condition is that of the namespace's own rows
# (`label_scope.without_shadows`). A search document names no memory id, so it stands for
# the live row of its identity; a version counts only under the live row's id. The
# receipts are point ranges of the sort key, one a key; the rows, their versions and their
# search documents are read by the namespace's names and the keys' skip indexes.
_ROW_READERS_SQL = """
    SELECT toString(v.memory_id) AS id, v.agent AS agent, v.user_id AS user_id,
           v.session_id AS session_id, v.memory_key AS memory_key,
           uniqExact(r.reader) AS readers,
           uniqExactIf((r.reader, r.session_id), r.session_id != '-') AS sessions,
           uniqExact(r.day) AS days
    FROM (
        SELECT item_key, version, nullIf(content_sha256, '') AS sha, {reader} AS reader,
               session_id, toDate(ts, 'UTC') AS day
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'memory'
          AND item_key IN {keys:Array(String)} AND ts >= {since:DateTime}
          AND operation IN {recall_ops:Array(String)} AND {served}
          AND (version != 0 OR content_sha256 != '')
    ) AS r
    INNER JOIN (
        SELECT h.memory_id AS memory_id, h.agent AS agent, h.user_id AS user_id,
               h.session_id AS session_id, h.memory_key AS memory_key,
               s.version AS version, s.sha AS sha
        FROM (
            SELECT agent, user_id, session_id, memory_key, memory_id FROM loom.memory FINAL
            WHERE org = {org:String} AND /*label*/ AND tombstoned_at IS NULL
              AND status IN {statuses:Array(String)} AND memory_key IN {keys:Array(String)}
        ) AS h
        INNER JOIN (
            SELECT agent, user_id, session_id, memory_key, memory_id, version,
                   nullIf(content_sha256, '') AS sha, 1 AS stored
            FROM loom.memory_versions
            WHERE org = {org:String} AND /*label*/ AND memory_key IN {keys:Array(String)}
            UNION ALL
            SELECT agent, user_id, session_id, memory_key, toUUIDOrZero(''), version,
                   nullIf(content_sha256, ''), 0
            FROM loom.memory_embeddings
            WHERE org = {org:String} AND /*label*/ AND memory_key IN {keys:Array(String)}
        ) AS s
          ON s.agent = h.agent AND s.user_id = h.user_id AND s.session_id = h.session_id
         AND s.memory_key = h.memory_key
        WHERE s.stored = 0 OR s.memory_id = h.memory_id
    ) AS v
      ON (r.item_key = v.memory_key AND r.version = v.version)
      OR (r.item_key = v.memory_key AND r.sha = v.sha)
    GROUP BY v.memory_id, v.agent, v.user_id, v.session_id, v.memory_key
    HAVING readers >= {min_readers:UInt32} OR days >= {min_days:UInt32}
    LIMIT {lim:UInt32}
"""


# The bound of `runs_behind_keys`, which reads every receipt of the listed keys in the
# window. A statement past it is refused.
# not a setting: the op's p99 budget is 3,000 ms, and this read is one part of the answer
RUNS_MAX_SECONDS = 2

# The runs some memory keys were served to since `since`, and the grades of the newest
# of them. A run is a label a served receipt of the key carries: a read under no run and
# a read under an MCP session's own run are left out. The window function counts a key's
# runs after the grouping and before the cut, so `runs` is exact while the join looks
# for at most `examined` run rows a key, in the namespace alone: a run stored elsewhere
# joins to an empty `run_id` and takes no grade. Each key is one range of the sort key.
_RUNS_BEHIND_KEYS_SQL = """
    WITH served AS (
        SELECT item_key, run_id, max(ts) AS last_served,
               count() OVER (PARTITION BY item_key) AS runs
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
          AND item_key IN {keys:Array(String)}
          AND ts >= {since:DateTime}
          AND run_id != {no_run:String} AND NOT match(run_id, {session_form:String})
          AND {served}
        GROUP BY item_key, run_id
        ORDER BY last_served DESC, run_id
        LIMIT {examined:UInt32} BY item_key
    )
    SELECT s.item_key AS memory_key, any(s.runs) AS runs, count() AS runs_examined,
           countIf(r.run_id != '') AS runs_readable,
           countIf(r.grade = 'pass') AS passed, countIf(r.grade = 'fail') AS failed
    FROM served AS s
    LEFT JOIN (
        SELECT run_id, grade FROM loom.agent_runs FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND run_id IN (SELECT run_id FROM served)
    ) AS r ON r.run_id = s.run_id
    GROUP BY s.item_key
    SETTINGS join_use_nulls = 0
""".replace("{served}", SERVED)


def served_params() -> dict[str, Any]:
    """The parameters `SERVED` binds: the inspecting consumers, from their one list."""
    return {"inspectors": list(INSPECTOR_CONSUMERS)}


def _item_params(
    org: str, ns: str, kind: str, key: str, since: datetime, until: datetime
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": ns,
        "kind": kind,
        "key": key,
        "since": since,
        "until": until,
        **served_params(),
    }


def _group_params(groups: Sequence[Sequence[tuple[int, str]]]) -> dict[str, Any]:
    """The parameters that number each pair by its group's place in `groups`, from 1,
    and tell an MCP session's own run from a run."""
    return {
        "pairs": [pair for group in groups for pair in group],
        "revs": [n for n, group in enumerate(groups, start=1) for _ in group],
        "session_form": SESSION_RUN_ID_SQL,
    }


async def revision_pairs(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    limit: int,
) -> list[ServedPair]:
    """The (version, content hash) pairs the item's served receipts hold in
    [`since`, `until`), most recently served first, at most `limit`."""
    with caller_shaped(_NARROW):
        rows = await ch.query_all(
            """
            SELECT version, content_sha256, count() AS receipts, max(ts) AS last_served
            FROM loom.read_receipts
            WHERE {item} AND {window} AND {served}
            GROUP BY version, content_sha256
            ORDER BY last_served DESC, version DESC, content_sha256
            LIMIT {lim:UInt32}
            """.replace("{item}", _ITEM)
            .replace("{window}", _WINDOW)
            .replace("{served}", SERVED),
            params={**_item_params(org, ns, kind, key, since, until), "lim": limit},
        )
    return [
        ServedPair(
            int(r["version"]), str(r["content_sha256"]), int(r["receipts"]), r["last_served"]
        )
        for r in rows
    ]


async def revision_counts(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
) -> list[RevisionCounts]:
    """The exact counts of the item's served receipts in [`since`, `until`) for each
    group of (version, content hash) pairs: `rev` is the group's place in `groups`, from
    1. A group with no receipt has no row, and a pair in no group is not counted."""
    with caller_shaped(_NARROW):
        rows = await ch.query_all(
            """
            SELECT rev, count() AS receipts, countIf(run_id = '-') AS unlabelled,
                   uniqExactIf(run_id, run_id != '-'
                               AND NOT match(run_id, {session_form:String})) AS runs,
                   uniqExactIf(run_id, match(run_id, {session_form:String})) AS session_runs,
                   uniqExact({reader}) AS readers,
                   min(ts) AS first_served, max(ts) AS last_served
            FROM (
                SELECT ts, run_id, user_id, actor,
                       {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                                    (version, content_sha256))] AS rev
                FROM loom.read_receipts
                WHERE {item} AND {window} AND {served}
                  AND (version, content_sha256) IN {pairs:Array(Tuple(UInt64, String))}
            )
            GROUP BY rev
            """.replace("{item}", _ITEM)
            .replace("{window}", _WINDOW)
            .replace("{served}", SERVED)
            .replace("{reader}", READER),
            params={
                **_item_params(org, ns, kind, key, since, until),
                **_group_params(groups),
            },
        )
    return [
        RevisionCounts(
            int(r["rev"]),
            int(r["receipts"]),
            int(r["unlabelled"]),
            int(r["runs"]),
            int(r["session_runs"]),
            int(r["readers"]),
            r["first_served"],
            r["last_served"],
        )
        for r in rows
    ]


async def run_tally(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
    run_namespaces: Sequence[str],
    listed: int,
) -> list[RunTally]:
    """For each group of (version, content hash) pairs, the run labels the item's served
    receipts carried in [`since`, `until`) counted by the run rows `run_namespaces` hold
    for them, with the `listed` readable labels served most recently. `rev` is the
    group's place in `groups`, from 1; a group no run read has no row. The run rows are
    read in `run_namespaces` alone."""
    with caller_shaped(RUNS_NARROW):
        rows = await ch.query_all(
            _RUN_TALLY_SQL,
            params={
                **_item_params(org, ns, kind, key, since, until),
                **_group_params(groups),
                "nss": list(run_namespaces),
                "listed": listed,
            },
        )
    return [
        RunTally(
            int(r["rev"]),
            int(r["runs"]),
            int(r["readable"]),
            int(r["elsewhere"]),
            int(r["ambiguous"]),
            int(r["passed"]),
            int(r["failed"]),
            int(r["ungraded"]),
            int(r["reported"]),
            int(r["retrieved_only"]),
            int(r["reliance_unknown"]),
            tuple(str(run) for run in r["listed"]),
        )
        for r in rows
    ]


async def run_comparison(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
    run_namespaces: Sequence[str],
    task_set: Mapping[str, Sequence[str]],
    listed: int,
) -> list[ComparedRuns]:
    """The run labels the item's served receipts carried in [`since`, `until`) for the
    two `groups` of (version, content hash) pairs, by the set of the groups each label
    was served, counted by the run rows `run_namespaces` hold for them. A run is counted
    when one row holds its label and `task_set` takes the row: for each field of
    `TASK_SET_FIELDS` the values taken, an empty list taking any. `listed` is the number
    of values each field lists. A set no label was served has no row. The run rows are
    read in `run_namespaces` alone. Each row carries the digest of its runs' labels,
    which `runs_cost` returns too."""
    with caller_shaped(RUNS_NARROW):
        rows = await ch.query_all(
            _RUN_COMPARISON_SQL,
            params={
                **_item_params(org, ns, kind, key, since, until),
                **_group_params(groups),
                "nss": list(run_namespaces),
                "listed": listed,
                **{f"set_{field}": list(task_set[field]) for field in TASK_SET_FIELDS},
            },
        )
    return [
        ComparedRuns(
            int(r["served"]),
            int(r["labels"]),
            int(r["elsewhere"]),
            int(r["ambiguous"]),
            int(r["outside"]),
            int(r["runs"]),
            int(r["passed"]),
            int(r["failed"]),
            int(r["ungraded"]),
            int(r["reported"]),
            int(r["retrieved_only"]),
            int(r["reliance_unknown"]),
            int(r["untimed"]),
            duration_p50=int(r["durations"][0]),
            duration_p90=int(r["durations"][1]),
            runs_digest=int(r["runs_digest"]),
            top={
                field: tuple((str(value), int(runs)) for value, runs in r[f"{field}_top"])
                for field in TASK_SET_FIELDS
            },
            other={field: int(r[f"{field}_other"]) for field in TASK_SET_FIELDS},
            differing=tuple(field for field in TASK_SET_FIELDS if r[f"{field}_differs"]),
        )
        for r in rows
    ]


async def runs_cost(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
    run_namespaces: Sequence[str],
    task_set: Mapping[str, Sequence[str]],
    now: datetime,
) -> list[RunsCost]:
    """The agent execution cost of the runs `run_comparison` counts on each side, for
    the same item, window, `groups`, `run_namespaces` and `task_set`: for the runs
    served the first group alone (`served` 1) and the second alone (2), how many have a
    known cost, their turns and what those cost, with the digest of the labels of
    every run this read held on the side: it equals `run_comparison`'s when both reads
    held the same runs there. A side none of whose runs has a known cost has no row. A
    run row that has not ended lasts until `now` where it is compared with the other
    runs of its session."""
    with caller_shaped(COST_NARROW):
        rows = await ch.query_all(
            _RUNS_COST_SQL,
            params={
                **_item_params(org, ns, kind, key, since, until),
                **_group_params(groups),
                "nss": list(run_namespaces),
                "now": now,
                "anonymous": list(ANONYMOUS_IDS),
                **{f"set_{field}": list(task_set[field]) for field in TASK_SET_FIELDS},
            },
        )
    return [
        RunsCost(
            int(r["served"]),
            int(r["runs"]),
            int(r["turns"]),
            float(r["cost"]),
            int(r["side_digest"]),
        )
        for r in rows
    ]


async def broad_readers(
    org: str,
    namespace: str,
    *,
    since: datetime,
    recall_ops: Sequence[str],
    min_readers: int,
    min_days: int,
    limit: int,
    statuses: Sequence[str],
    label: LabelScope,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory keys that at least `min_readers` readers
    read since `since`, or that were read on at least `min_days` UTC dates since then,
    the key of the most readers first: each with its `item_key`, `readers`, `sessions`
    (the distinct pairs of reader and session among the reads that named a session) and
    `days`. A read counts when its operation is one of `recall_ops` and no inspecting
    consumer made it. When the statement returns `limit` keys, it is sent again counting a
    key only where `label`, the request's scope of the namespace, admits a live row at it
    with a status of `statuses` (`_SERVED_KEYS`), so the list reaches `limit` only with
    keys the caller is served. A key's counts take every row's receipts under it: they
    choose the keys whose rows `row_readers` counts, and count for no row themselves.
    Below `limit` it can name a key no such row holds, which that read passes over.
    Whether the second statement is sent, and the rows it reads, follow rows the caller
    is not served, so the request's store figures are held back by `label` first
    (`request_work.withhold_store_parts_under`). Each statement is refused past
    `BREADTH_MAX_ROWS` rows or `BREADTH_MAX_SECONDS` seconds, and the second counts the
    rows the caller is not served, and the time they take, toward both: such rows still
    move its time and can take it past a bound, which the `pin` section answers with
    `breadth_unread` and a `degraded` entry."""
    await request_work.withhold_store_parts_under(org, label)
    client = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "since": since,
        "recall_ops": list(recall_ops),
        "min_readers": int(min_readers),
        "min_days": int(min_days),
        "lim": int(limit),
        **served_params(),
    }
    statement = _BROAD_READERS_SQL.replace("{reader}", READER).replace("{served}", SERVED)
    with (
        statement_timeout(BREADTH_MAX_SECONDS),
        statement_ceilings(max_rows_to_read=BREADTH_MAX_ROWS),
    ):
        named = await client.query_all(statement.replace("{kept}", ""), params=params)
        if len(named) < limit:
            return named
        served: dict[str, Any] = {**params, "statuses": list(statuses)}
        sql = label_scope.fill(
            statement.replace("{kept}", _SERVED_KEYS), label, served, table="loom.memory"
        )
        return await client.query_all(sql, params=served)


async def row_readers(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    since: datetime,
    recall_ops: Sequence[str],
    min_readers: int,
    min_days: int,
    limit: int,
    statuses: Sequence[str],
    label: LabelScope,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live rows under `keys`, stored under the namespace's own name with a status of
    `statuses`, that `label`, the request's scope of the namespace, admits and that at
    least `min_readers` readers read since `since` or that were read on at least `min_days`
    UTC dates since then, as `broad_readers` counts a key: each with its memory id as `id`,
    its identity and key, `readers`, `sessions` and `days`. A read counts for the row whose
    version or search document its receipt names, or one of whose versions holds its hash,
    each judged by `label` (`_ROW_READERS_SQL`), so no count depends on a row `label`
    leaves out, past one that holds the same text. At most `limit` rows a slice of `keys`;
    no keys, no statement. The statement reads the receipts of every row under the keys
    and the rows, versions and search documents under the namespace's names, so the
    request's store figures are held back by `label` first
    (`request_work.withhold_store_parts_under`). Each statement is refused past
    `ROWS_MAX_ROWS` rows or `BREADTH_MAX_SECONDS` seconds, which rows the caller is not
    served count toward, as they do for `broad_readers`."""
    await request_work.withhold_store_parts_under(org, label)
    if not keys:
        return []
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": sorted(set(keys)),
        "since": since,
        "recall_ops": list(recall_ops),
        "min_readers": int(min_readers),
        "min_days": int(min_days),
        "lim": int(limit),
        "statuses": list(statuses),
        **served_params(),
    }
    sql = label_scope.fill(
        _ROW_READERS_SQL.replace("{reader}", READER).replace("{served}", SERVED),
        label_scope.without_shadows(label),
        params,
        table="loom.memory",
    )
    with (
        statement_timeout(BREADTH_MAX_SECONDS),
        statement_ceilings(max_rows_to_read=ROWS_MAX_ROWS),
    ):
        return await query_all_sliced(ch or _default_client(), sql, params, "keys")


async def readers_by_key(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[str, str]],
    *,
    since: datetime,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], frozenset[str]]:
    """For each of `pairs`, a memory key of the namespace and a content hash, the
    readers the receipts name (`READER`) as served that content of the key since
    `since`, at most `MAX_SERVED_READERS + 1` of them. A receipt that recorded no
    content hash is left out, and a pair with no receipt has no entry. No pairs: no
    statement. The pairs go a form field a statement, each under the caller-shaped
    ceilings: a pair is in one statement, so its readers are counted whole."""
    if not pairs:
        return {}
    client = ch or _default_client()
    readers: dict[tuple[str, str], frozenset[str]] = {}
    with caller_shaped(SERVED_TO_NARROW):
        for part in chunks_multi(
            [(str(key), str(sha)) for key, sha in pairs],
            widths=lambda pair: (rendered_width(pair[0]), rendered_width(pair)),
        ):
            rows = await client.query_all(
                _READERS_BY_KEY_SQL,
                params={
                    "org": org,
                    "ns": namespace,
                    "since": since,
                    "keys": sorted({key for key, _ in part}),
                    "pairs": part,
                },
            )
            for r in rows:
                pair = (str(r["item_key"]), str(r["content_sha256"]))
                readers[pair] = frozenset(str(n) for n in r["readers"])
    return readers


async def runs_behind_keys(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    since: datetime,
    examined: int,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """For each of `keys`, a memory key of the namespace, the runs its served receipts
    name since `since`: `runs` (every such run, exact), `runs_examined` (the newest of
    them whose run rows were looked for, at most `examined`), `runs_readable` (the
    examined runs with a run row in the namespace) and, of those, `passed` and `failed`.
    A key no run was served has no entry, and no keys send no statement. The keys go a
    slice a statement: a key is in one slice, which answers its whole count. A statement
    is refused past `RUNS_MAX_SECONDS` seconds."""
    with statement_timeout(RUNS_MAX_SECONDS):
        rows = await query_all_sliced(
            ch or _default_client(),
            _RUNS_BEHIND_KEYS_SQL,
            {
                "org": org,
                "ns": namespace,
                "kind": MEMORY,
                "keys": sorted(set(keys)),
                "since": since,
                "no_run": SENTINEL,
                "session_form": SESSION_RUN_ID_SQL,
                "examined": int(examined),
                **served_params(),
            },
            "keys",
        )
    return {str(r["memory_key"]): r for r in rows}


# The memories one session's receipt lists; past it the read says it is cut.
SERVINGS_MAX = 5_000  # not a setting: the timeline's step bound
# The namespaces one session is looked for in; past it the read says it is cut.
NAMESPACES_MAX = 512  # not a setting: what one parameter of names carries
# The answer a receipt belongs to: its request, or its second for a read that had none.
_ANSWER = "if(request_id = '', concat('@', toString(toUnixTimestamp(ts))), request_id)"

# The memory keys of the namespaces judged (`{judged}`, or the org's, `/*names*/` left
# empty) whose every row under the namespace's own name and its derived shadow, live or
# deleted, the caller's label condition admits (`/*served*/`), each as (namespace, key).
# A receipt names a key and the revision it served, under the namespace's own name,
# whichever row served it: the shared row, a person's kept version or a labelled copy. So
# a receipt counts for the caller only where every row of its key is one it is served, and
# a key no row holds now counts for none, since nothing tells whether the rows removed were
# hidden from it. The rows are read at the keys the receipts name (`{keys}`, through the
# key's bloom index), those the condition leaves out too, which are only tested. The key's
# ngram index is not consulted: the bloom index already finds the keys' granules, and
# testing thousands of keys against the ngram index costs more than the whole read.
_EVERY_ROW_SERVED = """
    SELECT target, memory_key
    FROM (
        SELECT {target} AS target, memory_key, /*served*/ AS served
        FROM loom.memory FINAL
        WHERE org = {org:String}/*names*/ AND memory_key IN ({keys})
        SETTINGS ignore_data_skipping_indices = 'memory_key_ngram'
    )
    GROUP BY target, memory_key
    HAVING min(served) = 1
"""


def _every_row_served(
    scope: LabelScope, judged: Sequence[str] | None, params: dict[str, Any], keys: str
) -> str:
    """`_EVERY_ROW_SERVED` for the namespaces `judged` under `scope`, the caller's label
    scope over them, with the rows read at the keys the statement `keys` names; binds
    `judged` and the names of their rows in `params`. `judged` None judges the keys in
    every namespace of the org under `scope`, the caller's org-wide scope, which reads no
    derived shadow: a key with a shadow row is served in none."""
    names = ""
    if judged is not None:
        params["judged"] = sorted(judged)
        params["judged_names"] = naming.every_key_name(judged)
        names = " AND namespace IN {judged_names:Array(String)}"
    served = label_scope.namespaces_sql(scope, params, table="loom.memory")
    return (
        _EVERY_ROW_SERVED.replace("{target}", naming.target_sql())
        .replace("/*served*/", served)
        .replace("/*names*/", names)
        .replace("{keys}", keys)
    )


# The count of a page of sessions (`{receipts}`, the receipts counted): (session,
# namespace, memories served to everyone, to `own_subjects`), a memory counted once for
# each answer it was in.
_SERVED_COUNTS = f"""
    SELECT session_id AS sid, namespace AS ns, uniqExact({_ANSWER}, item_key) AS served,
           uniqExactIf({_ANSWER}, item_key, {own("actor")}) AS own_served
    FROM loom.read_receipts
    WHERE {{receipts}}
    GROUP BY sid, ns
    LIMIT 10000
"""
# The receipts of a page of sessions `_SERVED_COUNTS` counts.
_PAGE_RECEIPTS = (
    "org = {org:String} AND session_id IN {sids:Array(String)}"
    " AND kind = 'memory' AND ts >= {since:DateTime}"
)


async def _served_counts(
    receipts: str, params: dict[str, Any], ch: _CHClient | None
) -> list[tuple[str, str, int, int]]:
    """`_SERVED_COUNTS` of `receipts`, in slices of the page's sessions."""
    rows = await query_all_sliced(
        ch or _default_client(),
        _SERVED_COUNTS.replace("{receipts}", receipts),
        params,
        "sids",
    )
    return [(str(r["sid"]), str(r["ns"]), int(r["served"]), int(r["own_served"])) for r in rows]


async def receipt_namespaces(
    org: str,
    session_id: str,
    runs: Sequence[str],
    *,
    since: datetime,
    until: datetime,
    ch: _CHClient | None = None,
) -> list[str]:
    """The namespaces a memory was served from in the session, at most NAMESPACES_MAX + 1.
    In every namespace of the org, since where a session read is the question: the caller
    checks each."""
    head = (
        "SELECT DISTINCT namespace AS ns FROM loom.read_receipts"
        f" WHERE org = {{org:String}} AND {WINDOW} AND kind = 'memory'"
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT ns FROM ({head} AND {BY_SESSION} UNION ALL {head} AND {BY_RUN})"
        f" LIMIT {NAMESPACES_MAX + 1}",
        params={
            "org": org,
            "sid": session_id,
            "runs": list(runs),
            "since": since,
            "until": until,
        },
    )
    return [str(r["ns"]) for r in rows]


async def served_past_cap(
    org: str,
    session_id: str,
    runs: Sequence[str],
    scope: LabelScope,
    *,
    since: datetime,
    until: datetime,
    ch: _CHClient | None = None,
) -> bool:
    """Whether the session was served memories from more than NAMESPACES_MAX namespaces,
    `receipt_namespaces`' cut, a receipt counting only where `scope`, the caller's
    org-wide label scope, admits every row of its key (`_every_row_served` of no
    namespace list): a key with a row of a derived shadow, which that scope does not read,
    or no row now, counts in none."""
    params: dict[str, Any] = {
        "org": org,
        "sid": session_id,
        "runs": list(runs),
        "since": since,
        "until": until,
    }
    head = f"FROM loom.read_receipts WHERE org = {{org:String}} AND {WINDOW} AND kind = 'memory'"
    receipts = (
        f"SELECT namespace AS ns, item_key AS key {head} AND {BY_SESSION}"
        f" UNION ALL SELECT namespace AS ns, item_key AS key {head} AND {BY_RUN}"
    )
    served = _every_row_served(scope, None, params, f"SELECT key FROM ({receipts})")
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT count() AS n
        FROM (
            SELECT DISTINCT ns FROM ({receipts})
            WHERE (ns, key) IN ({served})
            LIMIT {NAMESPACES_MAX + 1}
        )
        """,
        params=params,
    )
    return bool(rows) and int(rows[0]["n"]) > NAMESPACES_MAX


async def session_servings(
    rows: SessionRows,
    scope: LabelScope,
    judged: Sequence[str] = (),
    *,
    withheld: bool = False,
    ch: _CHClient | None = None,
) -> tuple[list[Serving], bool]:
    """The memories the session was served that the caller may see, one for each answer a
    memory was in, in time order, and whether there are more than SERVINGS_MAX. An answer
    that holds several versions of a memory (`memory.history`) served its newest. In the
    namespaces of `judged`, where `scope`, the caller's label scope over the session's
    namespaces, may hide a row, a receipt is kept only where the caller is served every
    row of its key (`_EVERY_ROW_SERVED`), before the cut, or, `withheld`, none is kept;
    none judged, the statement is the plain read of the receipts."""
    inner = labelled(
        "namespace AS ns, item_key AS mem_key, request_id AS rid,"
        f" {_ANSWER} AS answer, ts AS at, operation AS op, version AS ver,"
        f" content_sha256 AS sha, run_id AS run, {own('actor')} AS mine",
        "loom.read_receipts",
        f"kind = 'memory' AND {seen('actor')}",
    )
    params = rows.params()
    kept = ""
    if judged and withheld:
        params["judged"] = sorted(judged)
        kept = "WHERE ns NOT IN {judged:Array(String)}"
    elif judged:
        keys = labelled(
            "item_key",
            "loom.read_receipts",
            "kind = 'memory' AND namespace IN {judged:Array(String)}",
        )
        served = _every_row_served(scope, judged, params, keys)
        kept = f"WHERE ns NOT IN {{judged:Array(String)}} OR (ns, mem_key) IN ({served})"
    found = await (ch or _default_client()).query_all(
        f"""
        SELECT ns, mem_key, answer, any(rid) AS request, min(at) AS served_at,
               any(op) AS operation_v, argMax(ver, (at, ver)) AS version_v,
               argMax(sha, (at, ver)) AS sha_v,
               groupUniqArray(4)(run) AS runs_v, max(mine) AS own_v
        FROM ({inner})
        {kept}
        GROUP BY ns, mem_key, answer
        ORDER BY served_at, answer, ns, mem_key
        LIMIT {SERVINGS_MAX + 1}
        """,
        params=params,
    )
    servings = [
        Serving(
            namespace=str(r["ns"]),
            memory_key=str(r["mem_key"]),
            answer=str(r["answer"]),
            request_id=str(r["request"]),
            served_at=as_aware_utc(r["served_at"]),
            operation=str(r["operation_v"]),
            version=int(r["version_v"]),
            content_sha256=hash_text(r["sha_v"]),
            runs=tuple(str(run) for run in r["runs_v"]),
            own=bool(r["own_v"]),
        )
        for r in found[:SERVINGS_MAX]
    ]
    return servings, len(found) > SERVINGS_MAX


async def served_counts(
    org: str,
    session_ids: Sequence[str],
    *,
    own_subjects: Sequence[str],
    since: datetime,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, int, int]]:
    """(session, namespace, memories served to everyone, to `own_subjects`) of each of
    `session_ids` since `since`, a memory counted once for each answer it was in. A read
    that named only a run is in no count. In every namespace of the org, since where a
    session read is part of the question: the caller checks each and takes one count."""
    params = {
        "org": org,
        "sids": list(session_ids),
        "own_subjects": list(own_subjects),
        "since": since,
    }
    return await _served_counts(_PAGE_RECEIPTS, params, ch)


async def judged_served_counts(
    org: str,
    session_ids: Sequence[str],
    namespaces: Sequence[str],
    *,
    scope: LabelScope,
    own_subjects: Sequence[str],
    since: datetime,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, int, int]]:
    """`served_counts` of `namespaces` alone, where `scope`, the caller's label scope over
    them, may hide a row: a receipt counts only where the caller is served every row of its
    key (`_EVERY_ROW_SERVED`). No namespace, no statement."""
    if not namespaces:
        return []
    params: dict[str, Any] = {
        "org": org,
        "sids": list(session_ids),
        "own_subjects": list(own_subjects),
        "since": since,
    }
    receipts = f"{_PAGE_RECEIPTS} AND namespace IN {{judged:Array(String)}}"
    served = _every_row_served(
        scope, namespaces, params, f"SELECT item_key FROM loom.read_receipts WHERE {receipts}"
    )
    return await _served_counts(f"{receipts} AND (namespace, item_key) IN ({served})", params, ch)
