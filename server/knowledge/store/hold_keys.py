"""The keys of legal holds on content namespaces, under the Postgres authority
(docs/architecture/legal-holds.md#holds-on-content-shards): one key per hold in
`loom.content_hold_keys`, and in `loom.content_hold_source_keys` each source key that seals
a version a hold keeps, re-wrapped under the hold's key by the transaction that deletes it
(schemas/pg_migrations/203_content_hold_keys.sql).

Postgres makes a hold key as it makes a source key, with `gen_random_bytes`, wrapped under
the org's newest wrap (`make`), and re-wraps a source key in SQL (`rewrap`), so the source
key's bytes never leave the statement. A read of a version whose source key is gone opens it
through a row of an active hold (`held_source_key_sql`, which `source_keys` reads beside the
source key). The hold key's bytes reach a process only to wrap and open the document keys of
`held_keys` rows on the shard (`unwrapped`). ClickHouse-only and Loom Lite never call this
module.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any
from uuid import UUID

from server.core.content_keys import lock_for_keys, newest_wrap_sql
from server.core.listed_names import quoted_name
from server.core.seal import WRAP_MODE, wrap_key_sql
from server.knowledge.domain.content_seal import HoldKey

# A hold: its namespace and number. A source key a hold keeps: the hold, then the key's
# namespace, source and number.
HoldRef = tuple[str, int]
KeptKey = tuple[str, int, str, UUID, int]

# The plain key of the hold row `hk`, NULL when its wrap is gone.
_HOLD_KEY = f"decrypt(hk.wrapped, {wrap_key_sql('hk', 'generation')}, '{WRAP_MODE}')"


def held_source_key_sql(org_sql: str) -> str:
    """The key of the source key `m` (m.namespace, m.source_id, m.key_no) of org `org_sql`,
    kept by an active hold, through the first such hold's row: NULL when no active hold
    keeps it."""
    return f"""(
    SELECT decrypt(o.wrapped, {_HOLD_KEY}, '{WRAP_MODE}')
    FROM loom.content_hold_source_keys o
    JOIN loom.content_hold_keys hk
      ON hk.org = o.org AND hk.namespace = o.namespace AND hk.hold_no = o.hold_no
    JOIN loom.legal_holds h
      ON h.org = o.org AND h.namespace = o.namespace AND h.hold_no = o.hold_no
     AND h.state = 'active'
    WHERE o.org = {org_sql} AND o.key_namespace = m.namespace AND o.source_id = m.source_id
      AND o.key_no = m.key_no AND hk.wrapped IS NOT NULL
    ORDER BY o.namespace, o.hold_no
    LIMIT 1
)"""


# A key for each hold of $2, $3 that has none, wrapped under the org's newest wrap. Two
# callers making one hold's key meet on the primary key.
_MAKE = f"""
INSERT INTO loom.content_hold_keys (org, namespace, hold_no, generation, wrapped)
SELECT $1, m.namespace, m.hold_no, w.generation,
       encrypt(gen_random_bytes(32), w.key, '{WRAP_MODE}')
FROM unnest($2::text[], $3::integer[]) AS m(namespace, hold_no)
CROSS JOIN LATERAL {newest_wrap_sql("$1")} AS w
WHERE NOT EXISTS (
    SELECT 1 FROM loom.content_hold_keys k
    WHERE k.org = $1 AND k.namespace = m.namespace AND k.hold_no = m.hold_no
)
ORDER BY m.namespace COLLATE "C", m.hold_no
ON CONFLICT DO NOTHING
"""

# Each source key of $4, $5, $6 re-wrapped under the key of the hold $2, $3 it is paired
# with: from the source key while it is stored, else from another hold's row of it. A pair
# whose hold has no key, or whose source key neither is stored nor is kept, writes nothing.
_REWRAP = f"""
INSERT INTO loom.content_hold_source_keys
    (org, namespace, hold_no, key_namespace, source_id, key_no, wrapped)
SELECT $1, m.namespace, m.hold_no, m.key_namespace, m.source_id, m.key_no,
       encrypt(src.key, {_HOLD_KEY}, '{WRAP_MODE}')
FROM unnest($2::text[], $3::integer[], $4::text[], $5::uuid[], $6::smallint[])
    AS m(namespace, hold_no, key_namespace, source_id, key_no)
JOIN loom.content_hold_keys hk
  ON hk.org = $1 AND hk.namespace = m.namespace AND hk.hold_no = m.hold_no
CROSS JOIN LATERAL (
    SELECT 0 AS o, decrypt(k.wrapped, {wrap_key_sql("k", "generation")}, '{WRAP_MODE}') AS key
    FROM loom.content_source_keys k
    WHERE k.org = $1 AND k.namespace = m.key_namespace AND k.source_id = m.source_id
      AND k.key_no = m.key_no AND k.wrapped IS NOT NULL
    UNION ALL
    SELECT 1, decrypt(x.wrapped, decrypt(xk.wrapped, {wrap_key_sql("xk", "generation")},
                      '{WRAP_MODE}'), '{WRAP_MODE}')
    FROM loom.content_hold_source_keys x
    JOIN loom.content_hold_keys xk
      ON xk.org = x.org AND xk.namespace = x.namespace AND xk.hold_no = x.hold_no
    WHERE x.org = $1 AND x.key_namespace = m.key_namespace AND x.source_id = m.source_id
      AND x.key_no = m.key_no AND xk.wrapped IS NOT NULL
    ORDER BY 1
    LIMIT 1
) AS src
WHERE hk.wrapped IS NOT NULL AND src.key IS NOT NULL
ORDER BY 2, 3, 4, 5, 6
ON CONFLICT DO NOTHING
"""

# The keys of the active holds $3 of the namespace $2.
_UNWRAPPED = f"""
SELECT hk.hold_no, {_HOLD_KEY} AS key FROM loom.content_hold_keys hk
JOIN loom.legal_holds h
  ON h.org = hk.org AND h.namespace = hk.namespace AND h.hold_no = hk.hold_no
 AND h.state = 'active'
WHERE hk.org = $1 AND hk.namespace = $2 AND hk.hold_no = ANY($3::integer[])
  AND hk.wrapped IS NOT NULL
"""

# The source keys of the content namespace $2 the active holds $3 of $4 keep.
_KEPT = """
SELECT o.hold_no, o.source_id, o.key_no FROM loom.content_hold_source_keys o
JOIN loom.legal_holds h
  ON h.org = o.org AND h.namespace = o.namespace AND h.hold_no = o.hold_no AND h.state = 'active'
WHERE o.org = $1 AND o.key_namespace = $2 AND o.namespace = $4 AND o.hold_no = ANY($3::integer[])
"""

# The holds with a key row and no active hold row: released, or gone with their namespace's
# erasure, whose delayed erasure the release leg runs before it deletes their rows. Up to $1
# of them in key order, starting at the hold whose place in that order is $2 modulo their
# count and wrapping round to the first: those from the start sort first (false sorts
# first). To number them the statement reads every key row of the table, one row per hold
# an erasure step made a key for, at each pass and whatever $1 is.
_LET_GO = """
WITH let_go AS (
    SELECT k.org, k.namespace, k.hold_no, count(*) OVER () AS total,
           row_number() OVER (ORDER BY k.org, k.namespace, k.hold_no) - 1 AS n
    FROM loom.content_hold_keys k
    WHERE NOT EXISTS (
        SELECT 1 FROM loom.legal_holds h
        WHERE h.org = k.org AND h.namespace = k.namespace AND h.hold_no = k.hold_no
          AND h.state = 'active'
    )
)
SELECT org, namespace, hold_no FROM let_go
ORDER BY n < $2::bigint % total, n
LIMIT $1
"""


async def make(conn: Any, org: str, holds: Iterable[HoldRef]) -> None:
    """Make the key of each of `holds` of `org` that has none, in the transaction `conn`
    holds, under the org's content key lock (`lock_for_keys`), as a source key is made."""
    wanted = sorted(set(holds))
    if not wanted:
        return
    await lock_for_keys(conn, [org])
    await conn.execute(_MAKE, org, [h[0] for h in wanted], [h[1] for h in wanted])


async def rewrap(conn: Any, org: str, kept: Iterable[KeptKey]) -> int:
    """Re-wrap each source key of `kept` under its hold's key, where the hold has no row of
    it yet, in the transaction `conn` holds, which deletes the source keys after: the rows
    written. A source key already deleted is re-wrapped from another hold's row of it, so
    every hold reads its versions through rows of its own."""
    wanted = sorted(set(kept))
    if not wanted:
        return 0
    columns = [list(c) for c in zip(*wanted, strict=True)]
    status = await conn.execute(_REWRAP, org, *columns)
    return int(status.rsplit(" ", 1)[-1])


async def unwrapped(
    conn: Any, org: str, namespace: str, hold_nos: Iterable[int]
) -> dict[int, HoldKey]:
    """The keys of the active holds `hold_nos` of `namespace` that have one, by number, for
    one step's or one read's `held_keys` rows: a caller keeps none past it."""
    wanted = sorted(set(hold_nos))
    if not wanted:
        return {}
    found: dict[int, HoldKey] = {}
    for r in await conn.fetch(_UNWRAPPED, org, namespace, wanted):
        if r["key"] is None:
            raise RuntimeError(f"the org {quoted_name(org)} has a hold key whose wrap is gone")
        found[int(r["hold_no"])] = HoldKey(bytes(r["key"]))
    return found


async def kept_keys(
    conn: Any, org: str, key_namespace: str, holds_namespace: str, hold_nos: Sequence[int]
) -> list[tuple[int, UUID, int]]:
    """(hold, source, key number) of each source key of `key_namespace` that an active hold
    of `hold_nos` of `holds_namespace` keeps: what the hold rule reads as a hold's keys."""
    if not hold_nos:
        return []
    rows = await conn.fetch(_KEPT, org, key_namespace, list(hold_nos), holds_namespace)
    return [(int(r["hold_no"]), r["source_id"], int(r["key_no"])) for r in rows]


async def let_go(conn: Any, limit: int, start: int) -> list[tuple[str, str, int]]:
    """Up to `limit` holds, (org, namespace, number), with a key and no active hold row, in
    key order: the read starts at the hold whose place in that order is `start`, 0 or more,
    modulo their count, and wraps round to the first."""
    rows = await conn.fetch(_LET_GO, limit, start)
    return [(str(r["org"]), str(r["namespace"]), int(r["hold_no"])) for r in rows]


async def delete_hold(conn: Any, org: str, namespace: str, hold_no: int) -> None:
    """Delete the hold's key and the source keys re-wrapped under it, in the transaction
    `conn` holds: what they kept is unreadable from its commit."""
    args = (org, namespace, hold_no)
    await conn.execute(
        "DELETE FROM loom.content_hold_source_keys "
        "WHERE org = $1 AND namespace = $2 AND hold_no = $3",
        *args,
    )
    await conn.execute(
        "DELETE FROM loom.content_hold_keys WHERE org = $1 AND namespace = $2 AND hold_no = $3",
        *args,
    )
