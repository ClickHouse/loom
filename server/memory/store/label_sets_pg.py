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
from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.core.set_ids import pg_int64
from server.memory.store.label_sets import RemovalKey

_SET: Final = """
INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces, actor)
VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (org, namespace, label_set_id)
DO UPDATE SET removed = false WHERE loom.label_sets.removed
RETURNING 1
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
    conn: Any = None,
) -> bool:
    """Store one label set of `shadow`, live; on `conn`, the transaction of a row that
    carries it, so the two commit together. Whether it was stored or made live again: a
    set held live changes nothing."""
    pg.refuse_unstorable({"namespace": shadow, "actor": actor})
    fetch = pg.fetch if conn is None else conn.fetch
    stored = await fetch(_SET, org, shadow, pg_int64(label_set_id), list(entries), actor)
    return bool(stored)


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
SET_COLUMNS: Final = (*SET_KEY, "input_namespaces", "first_at", "actor", "removed")
REMOVAL_KEY: Final = ("org", "namespace", "removed_namespace", "incarnation", "rule")
REMOVAL_TEXT_KEY: Final = ("org", "namespace", "removed_namespace", "rule")
REMOVAL_COLUMNS: Final = (*REMOVAL_KEY, "est_rows", "counted_at", "cleared", "actor")
# Each set's entries travel as JSON text: asyncpg makes a list of lists a 2-D array, which
# `unnest` flattens, and the jsonb codec would encode a str twice.
_COPY_SETS: Final = (
    f"INSERT INTO loom.label_sets ({', '.join(SET_COLUMNS)}) "
    "SELECT org, namespace, label_set_id, "
    "ARRAY(SELECT jsonb_array_elements_text(entries::jsonb)), first_at, actor, removed "
    "FROM unnest($1::text[], $2::text[], $3::bigint[], $4::text[], $5::timestamptz[], "
    "$6::text[], $7::boolean[]) "
    "AS r(org, namespace, label_set_id, entries, first_at, actor, removed) "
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
    stored; the rows inserted. Every key, entry and text is storable."""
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
