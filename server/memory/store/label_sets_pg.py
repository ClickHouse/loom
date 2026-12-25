"""loom.label_sets and loom.label_removals under the Postgres memory authority, as
`label_sets` keeps them in ClickHouse. One statement each: a set or an entry already held
stays as it is, a removed set or a cleared entry is live again, and an entry's estimate is
never lowered.

`label_set_id` is unsigned 64-bit in ClickHouse and `bigint` (signed) here
(`set_ids.pg_int64`).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Final

from server.core import pg
from server.core.set_ids import pg_int64, u64
from server.memory.store.label_sets import RemovalKey

_SET: Final = """
INSERT INTO loom.label_sets
    (org, namespace, label_set_id, input_namespaces, actor, item_set_id, item_count)
VALUES ($1, $2, $3, $4, $5, $6, $7)
ON CONFLICT (org, namespace, label_set_id)
DO UPDATE SET removed = false WHERE loom.label_sets.removed
"""
_CARRYING: Final = """
SELECT namespace, label_set_id, item_set_id
FROM loom.label_sets
WHERE org = $1 AND item_set_id = ANY($2::bigint[]) AND NOT removed
ORDER BY namespace, label_set_id
"""
_REMOVALS: Final = """
INSERT INTO loom.label_removals (org, namespace, removed_namespace, incarnation, rule, actor)
SELECT $1, $2, r.ns, r.inc, r.rule, $6
FROM unnest($3::text[], $4::bigint[], $5::text[]) AS r(ns, inc, rule)
ON CONFLICT (org, namespace, removed_namespace, incarnation, rule)
DO UPDATE SET cleared = false WHERE loom.label_removals.cleared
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
) -> None:
    """Store one label set of `shadow` with the item set it carries (0 for none), live; on
    `conn`, the transaction of a row that carries it, so the two commit together."""
    pg.refuse_unstorable({"namespace": shadow, "actor": actor})
    execute = pg.execute if conn is None else conn.execute
    await execute(
        _SET,
        org,
        shadow,
        pg_int64(label_set_id),
        list(entries),
        actor,
        pg_int64(item_set_id),
        item_count,
    )


async def carrying(org: str, item_set_ids: Iterable[int]) -> list[tuple[str, int, int]]:
    """(shadow, label set id, item set id) of each live label set that carries one of
    `item_set_ids`, sorted: one statement in the org's range."""
    ids = sorted({i for i in item_set_ids if i})
    if not ids:
        return []
    rows = await pg.fetch_rows(_CARRYING, org, [pg_int64(i) for i in ids])
    return sorted(
        (str(r["namespace"]), u64(int(r["label_set_id"])), u64(int(r["item_set_id"]))) for r in rows
    )


async def insert_removals(org: str, target: str, keys: Sequence[RemovalKey], *, actor: str) -> None:
    """Store removal entries of `target`, live; one already held keeps its estimate."""
    if not keys:
        return
    pg.refuse_unstorable({"namespace": target, "actor": actor})
    await pg.execute(
        _REMOVALS,
        org,
        target,
        [k[0] for k in keys],
        [int(k[1]) for k in keys],
        [k[2] for k in keys],
        actor,
    )
