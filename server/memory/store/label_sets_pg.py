"""loom.label_sets and loom.label_removals under the Postgres memory authority, as
`label_sets` keeps them in ClickHouse. One statement each, answering whether it changed a
row: a set or an entry already held stays as it is, a removed set or a cleared entry is live
again, and an entry's estimate is never lowered.

`label_set_id` is unsigned 64-bit in ClickHouse and `bigint` (signed) here
(`set_ids.pg_int64`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from server.core import pg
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
    org: str, shadow: str, label_set_id: int, entries: Sequence[str], *, actor: str
) -> bool:
    """Store one label set of `shadow`, live. Whether it was stored or made live again: a
    set held live changes nothing."""
    pg.refuse_unstorable({"namespace": shadow, "actor": actor})
    stored = await pg.fetch(_SET, org, shadow, pg_int64(label_set_id), list(entries), actor)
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
