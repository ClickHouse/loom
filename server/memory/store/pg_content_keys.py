"""The content keys a commit seals memory rows under, and the boot's seal of the rows stored
plain (storage-authority.md, "Content keys").

Postgres alone makes a key: a commit inserts one, with `gen_random_bytes`, for each
memory it writes that has none, after it holds the memories' head locks, and reads the
keys back in a second statement, which also sees a key another commit inserted
meanwhile. No process supplies a key's bytes or keeps them past its transaction, so no
stale copy can bring back a key an erasure deleted.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any
from uuid import UUID

from server.memory.domain.content_keys import SEALED, seal_row

# A memory's key: its (org, namespace, memory_id).
KeyRef = tuple[str, str, UUID]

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


def key_ref(row: Any) -> KeyRef:
    """The key of a memory row: its org, namespace and memory_id."""
    return (str(row["org"]), str(row["namespace"]), UUID(str(row["memory_id"])))


async def keys_for(conn: Any, refs: Iterable[KeyRef]) -> dict[KeyRef, bytes]:
    """The content key of each memory of `refs`, made by Postgres for one that has none,
    in the transaction `conn` holds. Its caller holds the memories' head locks and its
    namespaces' refusal locks, so no erasure deletes a key meanwhile."""
    wanted = sorted(set(refs))
    if not wanted:
        return {}
    cols = [[r[0] for r in wanted], [r[1] for r in wanted], [r[2] for r in wanted]]
    await conn.execute(_INSERT_KEYS, *cols)
    keys = {
        (str(r["org"]), str(r["namespace"]), r["key_id"]): bytes(r["key"])
        for r in await conn.fetch(_READ_KEYS, *cols)
    }
    if len(keys) != len(wanted):
        raise RuntimeError("a content key the commit made is missing")
    return keys


def sealed_rows(
    stored: Sequence[Any], rows: Sequence[dict[str, Any]], keys: dict[KeyRef, bytes]
) -> list[dict[str, Any]]:
    """Each of `rows` (the sparse form of `stored[i]`) sealed under its memory's key."""
    return [seal_row(row, keys[key_ref(s)]) for s, row in zip(stored, rows, strict=True)]


# ---- the boot's seal of the rows stored plain ------------------------------------------

_HEAD_KEY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
_REVISION_KEY = ("org", "namespace", "seq")


def _plain(table: str, key: tuple[str, ...], after: tuple[Any, ...] | None) -> str:
    """The plain rows of `table` after `after` on its primary key `key` (None: from its
    start), at most the last parameter many, locked in key order, as a commit locks heads."""
    names = ", ".join(key)
    places = ", ".join(f"${i + 1}" for i in range(len(key)))
    cursor = f"({names}) > ({places}) AND " if after is not None else ""
    limit = len(key) + 1 if after is not None else 1
    return (
        f"SELECT {names}, memory_id, row FROM {table} "
        f"WHERE {cursor}row IS NOT NULL AND NOT row ? '{SEALED}' "
        f"ORDER BY {names} LIMIT ${limit} FOR UPDATE"
    )


_SEAL_HEADS = """
UPDATE loom.memory_current c SET row = s.row
FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[],
            $7::jsonb[]) AS s(org, namespace, agent, user_id, session_id, memory_key, row)
WHERE (c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key)
    = (s.org, s.namespace, s.agent, s.user_id, s.session_id, s.memory_key)
"""
_SEAL_REVISIONS = """
UPDATE loom.memory_revisions r SET row = s.row
FROM unnest($1::text[], $2::text[], $3::bigint[], $4::jsonb[]) AS s(org, namespace, seq, row)
WHERE (r.org, r.namespace, r.seq) = (s.org, s.namespace, s.seq)
"""


async def seal_plain_heads(
    conn: Any, after: tuple[Any, ...] | None, limit: int
) -> tuple[int, tuple[Any, ...] | None]:
    """Seal up to `limit` plain heads after `after` (None: from the first), in this
    transaction: how many, and the key of the last one (None when none was left)."""
    return await _seal(conn, "loom.memory_current", _HEAD_KEY, _SEAL_HEADS, after, limit)


async def seal_plain_revisions(
    conn: Any, after: tuple[Any, ...] | None, limit: int
) -> tuple[int, tuple[Any, ...] | None]:
    """`seal_plain_heads` for the revisions whose payload is kept."""
    return await _seal(conn, "loom.memory_revisions", _REVISION_KEY, _SEAL_REVISIONS, after, limit)


async def _seal(
    conn: Any,
    table: str,
    key: tuple[str, ...],
    update: str,
    after: tuple[Any, ...] | None,
    limit: int,
) -> tuple[int, tuple[Any, ...] | None]:
    rows = await conn.fetch(_plain(table, key, after), *(after or ()), limit)
    if not rows:
        return 0, None
    keys = await keys_for(conn, [key_ref(r) for r in rows])
    sealed = sealed_rows(rows, [dict(r["row"]) for r in rows], keys)
    await conn.execute(update, *[[r[c] for r in rows] for c in key], sealed)
    return len(rows), tuple(rows[-1][c] for c in key)
