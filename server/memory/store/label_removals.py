"""loom.label_removals as the label upkeep worker keeps it: the entries due a count, the
count of the rows of a target that carry each entry, and the counted entries written back
(docs/architecture/labels.md).

A count is the verifying read of an entry. It reads every table whose rows carry
`reach_removed`, under the target and its shadow, and `FINAL` on a ReplacingMergeTree
table, so an older version of a row is not counted. Under the Postgres memory authority
memory heads and working-memory blocks are counted in Postgres, which holds them, and the
summary is read and written there. A written entry is a waited insert, as `label_sets`
writes it.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import ch, naming, pg
from server.core.datetimes import naive_utc_now
from server.core.label_scope import DEPENDENT_TABLES, LABELLED_TABLES
from server.memory.store.label_sets import REMOVALS

# not a setting: the entries one pass counts per org, the oldest count first
RECOUNT_ENTRIES_PER_PASS: Final = 500
# not a setting: the distinct entries the rows of one target are read for
CARRIED_MAX: Final = 10_000
# A count reads one array column within the target's key range; one that takes longer
# leaves its entries as they were.
_COUNT_SETTINGS: Final = {
    "select_sequential_consistency": 1,
    "use_query_condition_cache": 0,
    "max_execution_time": 120,
}
_READ_SETTINGS: Final = {"select_sequential_consistency": 1, "use_query_condition_cache": 0}
# A waited insert, as `label_sets` writes the summary.
_WRITE_SETTINGS: Final = {"insert_quorum": "auto", "insert_quorum_parallel": 0, "async_insert": 0}
# The tables a ReplacingMergeTree does not keep: every row there is one version.
_APPEND_ONLY: Final = frozenset({"loom.conversations", "loom.skills", "loom.chunks"})
# The tables Postgres holds under its memory authority, counted there.
_PG_HELD: Final = frozenset({"loom.memory", "loom.working_memory"})
# Every column of the summary a written entry sets; `version` is its insert time.
COLUMNS: Final = (
    "org",
    "namespace",
    "removed_namespace",
    "incarnation",
    "rule",
    "est_rows",
    "counted_at",
    "cleared",
    "actor",
)


@dataclass(frozen=True, slots=True)
class SummaryEntry:
    """One stored summary entry: rows of `target` carry `entry` (`est_rows` estimated at
    `counted_at`), and `cleared` once a count found none."""

    target: str
    namespace: str
    incarnation: int
    rule: str
    est_rows: int
    cleared: bool
    counted_at: datetime
    actor: str

    @property
    def entry(self) -> str:
        return f"{self.namespace}#{self.incarnation}:{self.rule}"


def counted(entry: SummaryEntry, rows: int, *, now: datetime) -> SummaryEntry:
    """`entry` as a count of `rows` leaves it: cleared at none, live with the count else."""
    return SummaryEntry(
        entry.target,
        entry.namespace,
        entry.incarnation,
        entry.rule,
        rows,
        rows == 0,
        now,
        entry.actor,
    )


def row_of(org: str, entry: SummaryEntry) -> dict[str, Any]:
    """The full summary row of `entry`: every column of `COLUMNS`."""
    return {
        "org": org,
        "namespace": entry.target,
        "removed_namespace": entry.namespace,
        "incarnation": entry.incarnation,
        "rule": entry.rule,
        "est_rows": entry.est_rows,
        "counted_at": entry.counted_at,
        "cleared": int(entry.cleared),
        "actor": entry.actor,
    }


def counted_tables() -> list[str]:
    """The ClickHouse tables a count reads: every table whose rows carry `reach_removed`,
    but those Postgres holds under its authority."""
    tables = LABELLED_TABLES | DEPENDENT_TABLES
    return sorted(tables - _PG_HELD if pg.enabled() else tables)


_FIELDS: Final = (
    "namespace, removed_namespace, incarnation, rule, est_rows, cleared, counted_at, actor"
)
_DUE: Final = "((cleared = 0 AND est_rows = 0) OR counted_at < now64(3) - INTERVAL 1 DAY)"
_CANDIDATES_SQL: Final = f"""
SELECT {_FIELDS}
FROM {REMOVALS} FINAL
WHERE org = {{org:String}} AND {_DUE}
ORDER BY counted_at
LIMIT {{cap:UInt32}}
"""
_CANDIDATES_PG: Final = f"""
SELECT {_FIELDS}
FROM loom.label_removals
WHERE org = $1 AND ((NOT cleared AND est_rows = 0) OR counted_at < now() - interval '1 day')
ORDER BY counted_at
LIMIT $2
"""
_TARGET_SQL: Final = f"""
SELECT {_FIELDS}
FROM {REMOVALS} FINAL
WHERE org = {{org:String}} AND namespace = {{target:String}}
LIMIT {{cap:UInt32}}
"""
_TARGET_PG: Final = f"""
SELECT {_FIELDS}
FROM loom.label_removals
WHERE org = $1 AND namespace = $2
LIMIT $3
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
_WRITE_PG: Final = f"""
INSERT INTO loom.label_removals ({", ".join(COLUMNS)})
SELECT $1, r.target, r.ns, r.inc, r.rule, r.n, now(), r.cleared, r.actor
FROM unnest($2::text[], $3::text[], $4::bigint[], $5::text[], $6::bigint[], $7::boolean[],
            $8::text[])
     AS r(target, ns, inc, rule, n, cleared, actor)
ON CONFLICT (org, namespace, removed_namespace, incarnation, rule)
DO UPDATE SET est_rows = EXCLUDED.est_rows, cleared = EXCLUDED.cleared,
              counted_at = EXCLUDED.counted_at
"""


def _count_sql(table: str) -> str:
    final = "" if table in _APPEND_ONLY else " FINAL"
    return f"""
SELECT entry, count() AS n
FROM {table}{final}
ARRAY JOIN reach_removed AS entry
WHERE org = {{org:String}} AND namespace IN ({{t:String}}, {{shadow:String}})
  AND notEmpty(reach_removed) AND has({{entries:Array(String)}}, entry)
GROUP BY entry
"""


def _carried_sql(table: str) -> str:
    # No FINAL: an entry only an older version carries is counted, and so found to be 0.
    return f"""
SELECT DISTINCT entry
FROM {table}
ARRAY JOIN reach_removed AS entry
WHERE org = {{org:String}} AND namespace IN ({{t:String}}, {{shadow:String}})
  AND notEmpty(reach_removed)
LIMIT {{cap:UInt32}}
"""


def _entry(row: Mapping[str, Any]) -> SummaryEntry:
    return SummaryEntry(
        target=str(row["namespace"]),
        namespace=str(row["removed_namespace"]),
        incarnation=int(row["incarnation"]),
        rule=str(row["rule"]),
        est_rows=int(row.get("est_rows") or 0),
        cleared=bool(row.get("cleared")),
        counted_at=row.get("counted_at") or naive_utc_now(),
        actor=str(row.get("actor") or ""),
    )


async def orgs(*, refused: Collection[str]) -> list[str]:
    """Every org whose summary holds an entry, but those `refused` names."""
    if pg.enabled():
        rows = await pg.fetch_rows(_ORGS_PG, sorted(refused))
    else:
        rows = await ch.get_client().query_all(
            _ORGS_SQL, {"refused": sorted(refused)}, settings=dict(_READ_SETTINGS)
        )
    return sorted(str(r["org"]) for r in rows)


async def candidates(org: str) -> list[SummaryEntry]:
    """The org's entries due a count, the oldest count first, at most
    `RECOUNT_ENTRIES_PER_PASS`: each live one no count has estimated yet, and each one
    last counted a day ago or more, cleared ones included."""
    if pg.enabled():
        rows = await pg.fetch_rows(_CANDIDATES_PG, org, RECOUNT_ENTRIES_PER_PASS)
    else:
        rows = await ch.get_client().query_all(
            _CANDIDATES_SQL,
            {"org": org, "cap": RECOUNT_ENTRIES_PER_PASS},
            settings=dict(_READ_SETTINGS),
        )
    return [_entry(r) for r in rows]


async def target_entries(org: str, target: str, *, cap: int) -> list[SummaryEntry]:
    """Every entry the summary holds for `target`, at most `cap`."""
    if pg.enabled():
        rows = await pg.fetch_rows(_TARGET_PG, org, target, cap)
    else:
        rows = await ch.get_client().query_all(
            _TARGET_SQL, {"org": org, "target": target, "cap": cap}, settings=dict(_READ_SETTINGS)
        )
    return [_entry(r) for r in rows]


async def count_carriers(org: str, target: str, entries: Iterable[str]) -> dict[str, int]:
    """How many rows of `target` and its shadow carry each of `entries` in
    `reach_removed`, summed over every table that carries it; an entry no row carries
    is absent. Raises when a count fails or runs past its time: nothing is left half
    counted."""
    wanted = sorted(set(entries))
    if not wanted:
        return {}
    names = [target, naming.shadow_of(target)]
    params = {"org": org, "t": names[0], "shadow": names[1], "entries": wanted}
    out: dict[str, int] = {}
    client = ch.get_client()
    for table in counted_tables():
        for r in await client.query_all(_count_sql(table), params, settings=dict(_COUNT_SETTINGS)):
            out[str(r["entry"])] = out.get(str(r["entry"]), 0) + int(r["n"])
    if pg.enabled():
        for sql in (_COUNT_MEMORY_PG, _COUNT_WORKING_PG):
            for r in await pg.fetch_rows(sql, org, names, wanted):
                out[str(r["entry"])] = out.get(str(r["entry"]), 0) + int(r["n"])
    return out


async def distinct_carried(org: str, target: str) -> set[str]:
    """The entries any row of `target` or its shadow carries in `reach_removed`, at most
    `CARRIED_MAX` a table."""
    names = [target, naming.shadow_of(target)]
    params = {"org": org, "t": names[0], "shadow": names[1], "cap": CARRIED_MAX}
    out: set[str] = set()
    client = ch.get_client()
    for table in counted_tables():
        rows = await client.query_all(_carried_sql(table), params, settings=dict(_COUNT_SETTINGS))
        out.update(str(r["entry"]) for r in rows)
    if pg.enabled():
        for sql in (_CARRIED_MEMORY_PG, _CARRIED_WORKING_PG):
            out.update(str(r["entry"]) for r in await pg.fetch_rows(sql, org, names, CARRIED_MAX))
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
        REMOVALS, [row_of(org, e) for e in entries], settings=dict(_WRITE_SETTINGS)
    )
