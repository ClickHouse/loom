"""The content keys Postgres makes, and the boot's seal of a table's rows stored plain
(storage-authority.md, "Content keys").

Postgres alone makes a key: a writer inserts one, with `gen_random_bytes`, for each
content id it writes that has none, after it holds the locks that order its writes, and
reads the keys back in a second statement, which also sees a key another writer inserted
meanwhile. No process supplies a key's bytes or keeps them past its transaction, so no
stale copy can bring back a key an erasure deleted.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from server.core.seal import KeyRef, Plain

_INSERT_KEYS = """
INSERT INTO loom.content_keys (org, namespace, key_id, key)
SELECT org, namespace, key_id, gen_random_bytes(32)
FROM unnest($1::text[], $2::text[], $3::uuid[]) AS m(org, namespace, key_id)
ORDER BY org COLLATE "C", namespace COLLATE "C", key_id
ON CONFLICT DO NOTHING
"""

_READ_KEYS = """
SELECT k.org, k.namespace, k.key_id, k.key
FROM unnest($1::text[], $2::text[], $3::uuid[]) AS m(org, namespace, key_id)
JOIN loom.content_keys k
  ON k.org = m.org AND k.namespace = m.namespace AND k.key_id = m.key_id
"""


def _columns(refs: list[KeyRef]) -> list[list[Any]]:
    return [[r[0] for r in refs], [r[1] for r in refs], [r[2] for r in refs]]


async def keys_for(conn: Any, refs: Iterable[KeyRef]) -> dict[KeyRef, bytes]:
    """The content key of each of `refs`, made by Postgres for one that has none, in the
    transaction `conn` holds. Its caller holds the locks that keep an erasure from
    deleting a key meanwhile."""
    wanted = sorted(set(refs))
    if not wanted:
        return {}
    await conn.execute(_INSERT_KEYS, *_columns(wanted))
    keys = await stored_keys(conn, wanted)
    if len(keys) != len(wanted):
        raise RuntimeError("a content key the commit made is missing")
    return keys


async def stored_keys(conn: Any, refs: Iterable[KeyRef]) -> dict[KeyRef, bytes]:
    """The content keys `refs` have, read in a statement of their own: one a row lock
    waited for is in its snapshot. A ref with no key is left out."""
    wanted = sorted(set(refs))
    if not wanted:
        return {}
    return {
        (str(r["org"]), str(r["namespace"]), r["key_id"]): bytes(r["key"])
        for r in await conn.fetch(_READ_KEYS, *_columns(wanted))
    }


# ---- the boot's seal of the rows stored plain ------------------------------------------


def _plain(plain: Plain, after: tuple[Any, ...] | None) -> str:
    """The plain rows of `plain` after `after` on its primary key (None: from its start),
    locked in key order, as a writer locks them: at most the next-to-last parameter many,
    and past the first only while the bytes stored before a row are under the last one
    (a document's text can be megabytes)."""
    names = ", ".join(c for c, _ in plain.key)
    places = ", ".join(f"${i + 1}" for i in range(len(plain.key)))
    cursor = f"({names}) > ({places}) AND " if after is not None else ""
    n = len(plain.key) if after is not None else 0
    selected = ", ".join([names, *(f"t.{c}" for c in plain.extra), f"t.{plain.column}"])
    return (
        f"WITH page AS (SELECT {names}, sum(size) OVER (ORDER BY {names}) - size AS before "
        f"FROM (SELECT {names}, pg_column_size({plain.column}) AS size "
        f"FROM loom.{plain.table} WHERE {cursor}{plain.column} IS NOT NULL "
        f"AND NOT ({plain.sealed_sql}) ORDER BY {names} LIMIT ${n + 1}) s) "
        f"SELECT {selected} FROM loom.{plain.table} t JOIN page USING ({names}) "
        f"WHERE page.before < ${n + 2} ORDER BY {names} FOR UPDATE OF t"
    )


def _update(plain: Plain) -> str:
    """The statement that stores the sealed values of rows of `plain` in place: it changes
    no head's liveness (`tests/unit/test_org_quota_census.py`)."""
    table, names = plain.table, [c for c, _ in plain.key]
    arrays = ", ".join(f"${i + 1}::{t}[]" for i, (_, t) in enumerate(plain.key))
    n = len(plain.key) + 1
    return (
        f"UPDATE loom.{table} t SET {plain.column} = s.sealed "
        f"FROM unnest({arrays}, ${n}::jsonb[]) AS s({', '.join(names)}, sealed) "
        f"WHERE ({', '.join(f't.{c}' for c in names)}) = ({', '.join(f's.{c}' for c in names)})"
    )


async def seal_plain(
    conn: Any, plain: Plain, after: tuple[Any, ...] | None, limit: int, max_bytes: int
) -> tuple[int, tuple[Any, ...] | None]:
    """Seal up to `limit` plain rows of `plain` after `after` (None: from the first), in
    this transaction, a row past the first only while the rows before it store less than
    `max_bytes`: how many, and the key of the last one (None when none was left)."""
    rows = await conn.fetch(_plain(plain, after), *(after or ()), limit, max_bytes)
    if not rows:
        return 0, None
    keys = await keys_for(conn, [plain.key_ref(r) for r in rows])
    sealed = [plain.seal(r[plain.column], keys[plain.key_ref(r)]) for r in rows]
    await conn.execute(_update(plain), *[[r[c] for r in rows] for c, _ in plain.key], sealed)
    return len(rows), tuple(rows[-1][c] for c, _ in plain.key)
