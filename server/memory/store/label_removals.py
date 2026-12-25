"""loom.label_removals as the label upkeep worker keeps it: the entries due a count, the
count of the rows of a target that carry each entry, and the counted entries written back
(docs/architecture/labels.md).

A count is the verifying read of an entry. One statement reads every table whose rows
carry `reach_removed` but the link ends (`counted_tables`), under the target and its
shadow, and `FINAL` on a ReplacingMergeTree table, so a row stored twice is counted once.
The estimate is the head rows that carry the entry: a head's chunks, embeddings and fields
go with it, and only an entry no head carries is estimated by the dependent and derived
rows, and the earlier versions of a head, that do. A version is read by a head's history
and by a read as of a past time, so an entry only an earlier version carries still hides
rows and is not cleared. Under the Postgres memory authority the heads it holds are counted
there (`_PG_HELD`), and the summary is read and written there. A written entry is a waited
insert, as `label_sets` writes it.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import Final

from server.core import ch, naming, pg
from server.core.label_scope import (
    LABELLED_TABLES,
    SUMMARY_COLUMNS,
    SummaryEntry,
    summary_entry,
)
from server.knowledge.domain.item_links import ENDS_TABLE
from server.memory.store.label_sets import CARRYING_TABLES, REMOVAL_COLUMNS, REMOVALS, removal_row

# not a setting: the entries one pass counts per org, the oldest count first
RECOUNT_ENTRIES_PER_PASS: Final = 500
# How long an entry a count cleared stays due: a row whose write found the entry live, and
# so wrote no summary entry, may land after the count, and the passes within this count it.
# not a setting: three passes of the worker's 300 s interval
RECHECK_SECONDS: Final = 900
# The distinct entries the rows of one target are read for; a read that meets it refuses
# rather than add a part (`CarriedPastBound`). The rows of a target that carry this many
# also carry more than the default `label_removals_max` lets an org's summary hold.
# not a setting: a statement bound
CARRIED_MAX: Final = 10_000
# The most one statement of a count, or of the read of what a target's rows carry, runs:
# it reads one array column within the target's key range; one that takes longer leaves
# its entries as they were.
# not a setting: the worker starts a target only with room for both statements
COUNT_SECONDS: Final = 120
_COUNT_SETTINGS: Final = {
    "select_sequential_consistency": 1,
    "use_query_condition_cache": 0,
    "max_execution_time": COUNT_SECONDS,
}
_READ_SETTINGS: Final = {"select_sequential_consistency": 1, "use_query_condition_cache": 0}
# A waited insert, as `label_sets` writes the summary.
_WRITE_SETTINGS: Final = {"insert_quorum": "auto", "insert_quorum_parallel": 0, "async_insert": 0}
# The tables a ReplacingMergeTree does not keep: every row there is one version.
_APPEND_ONLY: Final = frozenset(
    {
        "loom.conversations",
        "loom.skills",
        "loom.chunks",
        "loom.chunk_ivf",
        "loom.session_brief_revisions",
    }
)
# The tables whose heads Postgres holds under its memory authority, counted there, where a
# read finds them as soon as their write commits:
_PG_HELD: Final = frozenset(
    {
        # in `memory_current`; ClickHouse's row lands when its publication is sent, which a
        # pending publication holds back
        "loom.memory",
        # in `knowledge_heads`; ClickHouse's row of a version lands with its delivery
        "loom.documents",
        # in Postgres alone; ClickHouse's table stays as the first boot's copy left it
        "loom.working_memory",
        # in Postgres; ClickHouse's projection of a head carries its labels only once the
        # head shows the titler's work and its publication job ran
        "loom.conversation_threads",
    }
)
# The carrying tables a count leaves out: the link ends are the links again, by end, written
# by their view from `item_links`, so each link is counted once, there, and its ends carry
# what it carries.
_UNCOUNTED: Final = frozenset({ENDS_TABLE})


class CarriedPastBound(RuntimeError):
    """The rows of a target carry `CARRIED_MAX` distinct entries or more."""


def counted(entry: SummaryEntry, rows: int, *, now: datetime) -> SummaryEntry:
    """`entry` as a count of `rows` leaves it: cleared at none, live with the count else."""
    return dataclasses.replace(entry, est_rows=rows, cleared=rows == 0, counted_at=now)


def counted_tables() -> list[str]:
    """The ClickHouse tables a count reads: every table whose rows carry `reach_removed`
    (`label_sets.CARRYING_TABLES`) but the link ends, and those whose heads Postgres holds
    under its authority."""
    tables = CARRYING_TABLES - _UNCOUNTED
    return sorted(tables - _PG_HELD if pg.enabled() else tables)


_FIELDS: Final = ", ".join(SUMMARY_COLUMNS)
_DUE: Final = (
    "((cleared = 0 AND est_rows = 0) OR counted_at < now64(3) - INTERVAL 1 DAY"
    f" OR (cleared = 1 AND counted_at > now64(3) - INTERVAL {RECHECK_SECONDS} SECOND))"
)
_CANDIDATES_SQL: Final = f"""
SELECT {_FIELDS}
FROM {REMOVALS} FINAL
WHERE org = {{org:String}} AND {_DUE} AND NOT has({{skip:Array(String)}}, namespace)
ORDER BY counted_at
LIMIT {{cap:UInt32}}
"""
_CANDIDATES_PG: Final = f"""
SELECT {_FIELDS}
FROM loom.label_removals
WHERE org = $1 AND ((NOT cleared AND est_rows = 0) OR counted_at < now() - interval '1 day'
                   OR (cleared AND counted_at > now() - interval '{RECHECK_SECONDS} seconds'))
  AND NOT namespace = ANY($3::text[])
ORDER BY counted_at
LIMIT $2
"""
_ORGS_SQL: Final = f"""
SELECT DISTINCT org FROM {REMOVALS}
WHERE org NOT IN {{refused:Array(String)}}
LIMIT 100000
"""
_ORGS_PG: Final = """
SELECT DISTINCT org FROM loom.label_removals WHERE NOT org = ANY($1) LIMIT 100000
"""
_COUNT_MEMORY_PG: Final = """
SELECT e AS entry, count(*) AS n
FROM loom.memory_current, jsonb_array_elements_text(row->'reach_removed') AS e
WHERE org = $1 AND namespace = ANY($2) AND e = ANY($3)
GROUP BY e
"""
_COUNT_WORKING_PG: Final = """
SELECT e AS entry, count(*) AS n
FROM loom.working_memory, unnest(reach_removed) AS e
WHERE org = $1 AND namespace = ANY($2) AND e = ANY($3)
GROUP BY e
"""
_CARRIED_MEMORY_PG: Final = """
SELECT DISTINCT e AS entry
FROM loom.memory_current, jsonb_array_elements_text(row->'reach_removed') AS e
WHERE org = $1 AND namespace = ANY($2)
LIMIT $3
"""
_CARRIED_WORKING_PG: Final = """
SELECT DISTINCT e AS entry
FROM loom.working_memory, unnest(reach_removed) AS e
WHERE org = $1 AND namespace = ANY($2)
LIMIT $3
"""
_COUNT_DOCUMENTS_PG: Final = """
SELECT e AS entry, count(*) AS n
FROM loom.knowledge_heads, jsonb_array_elements_text(row->'reach_removed') AS e
WHERE org = $1 AND namespace = ANY($2) AND e = ANY($3)
GROUP BY e
"""
_CARRIED_DOCUMENTS_PG: Final = """
SELECT DISTINCT e AS entry
FROM loom.knowledge_heads, jsonb_array_elements_text(row->'reach_removed') AS e
WHERE org = $1 AND namespace = ANY($2)
LIMIT $3
"""
_COUNT_THREADS_PG: Final = """
SELECT e AS entry, count(*) AS n
FROM loom.conversation_threads, unnest(reach_removed) AS e
WHERE org = $1 AND namespace = ANY($2) AND e = ANY($3)
GROUP BY e
"""
_CARRIED_THREADS_PG: Final = """
SELECT DISTINCT e AS entry
FROM loom.conversation_threads, unnest(reach_removed) AS e
WHERE org = $1 AND namespace = ANY($2)
LIMIT $3
"""
_WRITE_PG: Final = f"""
INSERT INTO loom.label_removals ({", ".join(REMOVAL_COLUMNS)})
SELECT $1, r.target, r.ns, r.inc, r.rule, r.n, now(), r.cleared, r.actor
FROM unnest($2::text[], $3::text[], $4::bigint[], $5::text[], $6::bigint[], $7::boolean[],
            $8::text[])
     AS r(target, ns, inc, rule, n, cleared, actor)
ON CONFLICT (org, namespace, removed_namespace, incarnation, rule)
DO UPDATE SET est_rows = EXCLUDED.est_rows, cleared = EXCLUDED.cleared,
              counted_at = EXCLUDED.counted_at
"""


def _count_sql(table: str) -> str:
    """One table's part of a count: the rows of the target and its shadow that carry each
    entry asked, and whether they are head rows."""
    final = "" if table in _APPEND_ONLY else " FINAL"
    return f"""
SELECT entry, count() AS n, {int(table in LABELLED_TABLES)} AS head
FROM {table}{final}
ARRAY JOIN reach_removed AS entry
WHERE org = {{org:String}} AND namespace IN ({{t:String}}, {{shadow:String}})
  AND notEmpty(reach_removed) AND has({{entries:Array(String)}}, entry)
GROUP BY entry
"""


def _carried_sql(table: str) -> str:
    """One table's part of the read of the entries a target's rows carry. No FINAL: an
    entry only an older version carries is counted, and so found to be 0."""
    return f"""
SELECT DISTINCT entry
FROM {table}
ARRAY JOIN reach_removed AS entry
WHERE org = {{org:String}} AND namespace IN ({{t:String}}, {{shadow:String}})
  AND notEmpty(reach_removed)
"""


def count_sql(tables: Iterable[str]) -> str:
    """The one statement that counts the rows of a target that carry each entry over
    `tables`, the head rows (`heads`) and every row (`carried`): `max_execution_time`
    bounds the whole count."""
    parts = "\nUNION ALL\n".join(f"({_count_sql(t)})" for t in tables)
    return (
        f"SELECT entry, sumIf(n, head = 1) AS heads, sum(n) AS carried FROM ({parts})"
        " GROUP BY entry"
    )


def carried_sql(tables: Iterable[str]) -> str:
    """The one statement that reads the entries the rows of a target carry over `tables`,
    at most `CARRIED_MAX`."""
    parts = "\nUNION ALL\n".join(f"({_carried_sql(t)})" for t in tables)
    return f"SELECT DISTINCT entry FROM ({parts}) LIMIT {{cap:UInt32}}"


async def orgs(*, refused: Collection[str]) -> list[str]:
    """Every org whose summary holds an entry, but those `refused` names."""
    if pg.enabled():
        rows = await pg.fetch_rows(_ORGS_PG, sorted(refused))
    else:
        rows = await ch.get_client().query_all(
            _ORGS_SQL, {"refused": sorted(refused)}, settings=dict(_READ_SETTINGS)
        )
    return sorted(str(r["org"]) for r in rows)


async def candidates(org: str, *, skip: Collection[str] = ()) -> list[SummaryEntry]:
    """The org's entries due a count, the oldest count first, at most
    `RECOUNT_ENTRIES_PER_PASS`: each live one no count has estimated yet, each one last
    counted a day ago or more, cleared ones included, and each one a count cleared within
    `RECHECK_SECONDS`; none of a target `skip` names."""
    left_out = sorted(skip)
    if pg.enabled():
        rows = await pg.fetch_rows(_CANDIDATES_PG, org, RECOUNT_ENTRIES_PER_PASS, left_out)
    else:
        rows = await ch.get_client().query_all(
            _CANDIDATES_SQL,
            {"org": org, "cap": RECOUNT_ENTRIES_PER_PASS, "skip": left_out},
            settings=dict(_READ_SETTINGS),
        )
    return [summary_entry(r) for r in rows]


async def count_carriers(org: str, target: str, entries: Iterable[str]) -> dict[str, int]:
    """The rows of `target` and its shadow that carry each of `entries` in
    `reach_removed`, in one statement over every counted table: the head rows
    (`LABELLED_TABLES`), whose dependent rows go with them, or, for an entry no head
    carries, the dependent and derived rows, and the earlier versions of a head, that do.
    An entry no row carries is absent. Raises when the count fails or runs past its time:
    nothing is left half counted."""
    wanted = sorted(set(entries))
    if not wanted:
        return {}
    names = [target, naming.shadow_of(target)]
    params = {"org": org, "t": names[0], "shadow": names[1], "entries": wanted}
    rows = await ch.get_client().query_all(
        count_sql(counted_tables()), params, settings=dict(_COUNT_SETTINGS)
    )
    heads: Counter[str] = Counter({str(r["entry"]): int(r["heads"]) for r in rows})
    carried: Counter[str] = Counter({str(r["entry"]): int(r["carried"]) for r in rows})
    if pg.enabled():
        # Each statement is named here, so the census of labelled reads sees it; a thread
        # head is a derived row.
        for sql, head in (
            (_COUNT_MEMORY_PG, True),
            (_COUNT_DOCUMENTS_PG, True),
            (_COUNT_WORKING_PG, True),
            (_COUNT_THREADS_PG, False),
        ):
            for r in await pg.fetch_rows(sql, org, names, wanted):
                heads[str(r["entry"])] += int(r["n"]) if head else 0
                carried[str(r["entry"])] += int(r["n"])
    return {entry: heads[entry] or n for entry, n in carried.items() if n}


async def distinct_carried(org: str, target: str) -> set[str]:
    """The entries any row of `target` or its shadow carries in `reach_removed`. Raises
    `CarriedPastBound` when they are `CARRIED_MAX` or more, and the read's own error when
    it fails or runs past its time."""
    names = [target, naming.shadow_of(target)]
    params = {"org": org, "t": names[0], "shadow": names[1], "cap": CARRIED_MAX}
    rows = await ch.get_client().query_all(
        carried_sql(counted_tables()), params, settings=dict(_COUNT_SETTINGS)
    )
    out = {str(r["entry"]) for r in rows}
    if pg.enabled():
        for sql in (
            _CARRIED_MEMORY_PG,
            _CARRIED_DOCUMENTS_PG,
            _CARRIED_WORKING_PG,
            _CARRIED_THREADS_PG,
        ):
            out.update(str(r["entry"]) for r in await pg.fetch_rows(sql, org, names, CARRIED_MAX))
    # Each read stops at the bound, so one that met it leaves the union at it too.
    if len(out) >= CARRIED_MAX:
        raise CarriedPastBound(f"the rows carry {CARRIED_MAX} removal entries or more")
    return out


async def write_entries(org: str, entries: Sequence[SummaryEntry]) -> None:
    """Store `entries` whole, each over the one its key held."""
    if not entries:
        return
    if pg.enabled():
        # Postgres sets `counted_at` itself; an entry it cannot hold no row there carries.
        kept = [e for e in entries if not pg.unstorable([e.target, e.namespace, e.actor])]
        await pg.execute(
            _WRITE_PG,
            org,
            [e.target for e in kept],
            [e.namespace for e in kept],
            [e.incarnation for e in kept],
            [e.rule for e in kept],
            [e.est_rows for e in kept],
            [e.cleared for e in kept],
            [e.actor for e in kept],
        )
        return
    await ch.get_client().insert(
        REMOVALS, [removal_row(org, e) for e in entries], settings=dict(_WRITE_SETTINGS)
    )
