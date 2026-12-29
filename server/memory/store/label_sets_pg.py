"""loom.label_sets and loom.label_removals under the Postgres memory authority, as
`label_sets` keeps them in ClickHouse. One statement each, answering whether it changed a
row: a set or an entry already held stays as it is, a removed set or a cleared entry is live
again, and an entry's estimate is never lowered. The one-time copy of the first boot under
this authority (`label_state_boot`) inserts the rows ClickHouse holds, each as it is.

`label_set_id` is unsigned 64-bit in ClickHouse and `bigint` (signed) here
(`set_ids.pg_int64`).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from server.core import label_scope, pg
from server.core.datetimes import as_aware_utc
from server.core.set_ids import pg_int64, u64
from server.memory.store.label_sets import RemovalKey

_SET: Final = """
INSERT INTO loom.label_sets
    (org, namespace, label_set_id, input_namespaces, actor, item_set_id, item_count)
VALUES ($1, $2, $3, $4, $5, $6, $7)
ON CONFLICT (org, namespace, label_set_id)
DO UPDATE SET removed = false WHERE loom.label_sets.removed
RETURNING 1
"""
_ITEMS_CARRIED: Final = """
SELECT s.namespace, s.label_set_id, s.item_set_id, s.item_count
FROM loom.label_sets AS s
JOIN unnest($2::text[], $3::bigint[]) AS k(namespace, label_set_id)
  ON s.namespace = k.namespace AND s.label_set_id = k.label_set_id
WHERE s.org = $1 AND NOT s.removed
"""
_CARRYING: Final = """
SELECT namespace, label_set_id, item_set_id
FROM loom.label_sets
WHERE org = $1 AND item_set_id = ANY($2::bigint[]) AND NOT removed
"""
_REMOVALS: Final = """
INSERT INTO loom.label_removals (org, namespace, removed_namespace, incarnation, rule, actor)
SELECT $1, $2, r.ns, r.inc, r.rule, $6
FROM unnest($3::text[], $4::bigint[], $5::text[]) AS r(ns, inc, rule)
ON CONFLICT (org, namespace, removed_namespace, incarnation, rule)
DO UPDATE SET cleared = false WHERE loom.label_removals.cleared
RETURNING 1
"""


async def insert_set(
    org: str,
    shadow: str,
    label_set_id: int,
    entries: Sequence[str],
    *,
    actor: str,
    item_set_id: int = 0,
    item_count: int = 0,
    conn: Any = None,
) -> bool:
    """Store one label set of `shadow` with the item set it carries (0 for none), live; on
    `conn`, the transaction of a row that carries it, so the two commit together. Whether
    it was stored or made live again: a set held live changes nothing. Raises ValueError for
    a set that carries items under another id than its label's
    (`label_scope.refuse_misnamed_set`)."""
    label_scope.refuse_misnamed_set(label_set_id, entries, item_set_id)
    pg.refuse_unstorable({"namespace": shadow, "actor": actor})
    fetch = pg.fetch if conn is None else conn.fetch
    stored = await fetch(
        _SET,
        org,
        shadow,
        pg_int64(label_set_id),
        list(entries),
        actor,
        pg_int64(item_set_id),
        item_count,
    )
    return bool(stored)


async def items_carried(
    org: str, keys: Iterable[tuple[str, int]]
) -> dict[tuple[str, int], tuple[int, int]]:
    """`label_sets.items_carried` under the Postgres authority: one primary-key statement,
    each id unsigned again."""
    wanted = sorted(set(keys))
    if not wanted:
        return {}
    rows = await pg.fetch_rows(
        _ITEMS_CARRIED, org, [s for s, _ in wanted], [pg_int64(i) for _, i in wanted]
    )
    return {
        (str(r["namespace"]), u64(int(r["label_set_id"]))): (
            u64(int(r["item_set_id"])),
            int(r["item_count"]),
        )
        for r in rows
    }


async def carrying(org: str, item_set_ids: Iterable[int]) -> list[tuple[str, int, int]]:
    """(shadow, label set id, item set id) of each live label set that carries one of
    `item_set_ids`: one statement in the org's range."""
    ids = sorted({i for i in item_set_ids if i})
    if not ids:
        return []
    rows = await pg.fetch_rows(_CARRYING, org, [pg_int64(i) for i in ids])
    return [
        (str(r["namespace"]), u64(int(r["label_set_id"])), u64(int(r["item_set_id"]))) for r in rows
    ]


async def insert_removals(org: str, target: str, keys: Sequence[RemovalKey], *, actor: str) -> bool:
    """Store removal entries of `target`, live; one already held keeps its estimate.
    Whether one was stored or made live again: an entry held live changes nothing."""
    if not keys:
        return False
    pg.refuse_unstorable({"namespace": target, "actor": actor})
    stored = await pg.fetch(
        _REMOVALS,
        org,
        target,
        [k[0] for k in keys],
        [int(k[1]) for k in keys],
        [k[2] for k in keys],
        actor,
    )
    return bool(stored)


# The columns the one-time copy reads from ClickHouse and inserts, each table's key first,
# and the text columns of each key, which Postgres may not store.
SET_KEY: Final = ("org", "namespace", "label_set_id")
SET_TEXT_KEY: Final = ("org", "namespace")
SET_COLUMNS: Final = (
    *SET_KEY,
    "input_namespaces",
    "first_at",
    "actor",
    "removed",
    "item_set_id",
    "item_count",
)
REMOVAL_KEY: Final = ("org", "namespace", "removed_namespace", "incarnation", "rule")
REMOVAL_TEXT_KEY: Final = ("org", "namespace", "removed_namespace", "rule")
REMOVAL_COLUMNS: Final = (*REMOVAL_KEY, "est_rows", "counted_at", "cleared", "actor")
# Each set's entries travel as JSON text: asyncpg makes a list of lists a 2-D array, which
# `unnest` flattens, and the jsonb codec would encode a str twice.
_COPY_SETS: Final = (
    f"INSERT INTO loom.label_sets ({', '.join(SET_COLUMNS)}) "
    "SELECT org, namespace, label_set_id, "
    "ARRAY(SELECT jsonb_array_elements_text(entries::jsonb)), first_at, actor, removed, "
    "item_set_id, item_count "
    "FROM unnest($1::text[], $2::text[], $3::bigint[], $4::text[], $5::timestamptz[], "
    "$6::text[], $7::boolean[], $8::bigint[], $9::integer[]) "
    "AS r(org, namespace, label_set_id, entries, first_at, actor, removed, item_set_id, "
    "item_count) "
    "ON CONFLICT DO NOTHING"
)
_COPY_REMOVALS: Final = (
    f"INSERT INTO loom.label_removals ({', '.join(REMOVAL_COLUMNS)}) "
    "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::bigint[], $5::text[], "
    "$6::bigint[], $7::timestamptz[], $8::boolean[], $9::text[]) "
    "ON CONFLICT DO NOTHING"
)


async def copy_sets(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert label sets read from ClickHouse, each kept as it is if its key is already
    stored, with the id and count of the item set it carries, whose rows the copy inserts
    beside it (`label_item_sets_pg.copy_rows`). The rows inserted. Every key, entry and text
    is storable."""
    if not rows:
        return 0
    status = await conn.execute(
        _COPY_SETS,
        [str(r["org"]) for r in rows],
        [str(r["namespace"]) for r in rows],
        [pg_int64(int(r["label_set_id"])) for r in rows],
        [json.dumps([str(e) for e in r["input_namespaces"]]) for r in rows],
        [as_aware_utc(r["first_at"]) for r in rows],
        [str(r["actor"]) for r in rows],
        [bool(r["removed"]) for r in rows],
        [pg_int64(int(r["item_set_id"])) for r in rows],
        [int(r["item_count"]) for r in rows],
    )
    return int(status.split()[-1])


async def copy_removals(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert removal entries read from ClickHouse, each kept as it is if its key is
    already stored; the rows inserted. Every key and text is storable."""
    if not rows:
        return 0
    status = await conn.execute(
        _COPY_REMOVALS,
        *([str(r[c]) for r in rows] for c in ("org", "namespace", "removed_namespace")),
        [int(r["incarnation"]) for r in rows],
        [str(r["rule"]) for r in rows],
        [int(r["est_rows"]) for r in rows],
        [as_aware_utc(r["counted_at"]) for r in rows],
        [bool(r["cleared"]) for r in rows],
        [str(r["actor"]) for r in rows],
    )
    return int(status.split()[-1])


# As `label_sets._SETS_NAMING` and `label_sets._ENTRIES_NAMING`. The incarnation's test and
# its cast are one expression: the planner may order AND terms, and a person entry
# (`user:<p>`) has no number to cast.
_SETS_NAMING: Final = """
SELECT namespace, label_set_id FROM loom.label_sets
WHERE org = $1 AND NOT (namespace = ANY($3::text[]))
  AND EXISTS (
    SELECT 1 FROM unnest(input_namespaces) AS e
    WHERE split_part(e, '#', 1) = ANY($2::text[])
      AND CASE WHEN split_part(e, '#', 2) ~ '^[0-9]{1,20}$'
               THEN split_part(e, '#', 2)::numeric < $4::bigint END)
ORDER BY namespace, label_set_id
"""
_ENTRIES_NAMING: Final = """
SELECT namespace, removed_namespace, incarnation, rule FROM loom.label_removals
WHERE org = $1 AND removed_namespace = ANY($2::text[]) AND incarnation < $3
  AND NOT (namespace = ANY($2::text[]))
ORDER BY namespace, removed_namespace, incarnation, rule
"""


async def sets_naming(
    org: str, names: Sequence[str], shadows: Sequence[str], before: int
) -> list[tuple[str, int]]:
    """`label_sets.sets_naming` under the Postgres authority, each id unsigned again."""
    rows = await pg.fetch_rows(_SETS_NAMING, org, list(names), list(shadows), before)
    return [(str(r["namespace"]), u64(int(r["label_set_id"]))) for r in rows]


async def entries_naming(org: str, names: Sequence[str], before: int) -> list[tuple[str, str]]:
    """`label_sets.entries_naming` under the Postgres authority."""
    rows = await pg.fetch_rows(_ENTRIES_NAMING, org, list(names), before)
    return [
        (str(r["namespace"]), f"{r['removed_namespace']}#{int(r['incarnation'])}:{r['rule']}")
        for r in rows
    ]
