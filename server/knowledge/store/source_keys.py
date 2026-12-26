"""The keys content shards seal under, under the Postgres authority (docs/architecture/
storage-authority.md, "Content shard keys"): the statements on `loom.content_source_keys`
and the read of an org's speaker key (`loom.content_speaker_keys`).

A source key belongs to a (namespace, source_id) address: a connector source of the
namespace, or `content_seal.DIRECT` for its direct writes and uploads. Postgres alone makes
one, with `gen_random_bytes`, wrapped under the org's newest wrap key, numbered one past the
address's last row, keyed or not. A head names the number of the key that wrapped its
document key, so a read asks for keys by number and a key made after an erasure never
stands in for an earlier one. A key row whose wrap is gone is an internal error, never a key
erased: while the org exists, no write of Loom's deletes a wrap a key is still under. The
org's deletion deletes its wraps and keeps its key rows, so for a deleted org `read_keys`
and `speaker_key` raise instead of answering empty. `writer_keys` must never run for a
deleting or deleted org: its lock would make the org a new first wrap, and its old keys
would then open to wrong bytes.

Two statements, as design section 2.4 splits them:
- The read (`read_keys`): the unwrapped keys of the numbers a request's rows name. It makes
  no key and takes no lock. A number it does not answer was erased: its rows answer as
  missing.
- The writer's (`writer_keys`), once a batch: the key that seals each address's new
  versions, made where the address has none, only for an `active` or `moving` namespace
  and a live source, under the org's content key lock, shared, as `server/core/content_keys.py`
  makes main's keys.
A caller holds the keys for its batch or request alone: nothing here keeps a key. ClickHouse-
only and Loom Lite never call this module.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from uuid import UUID

from server.core.content_keys import lock_for_keys, mark_deleted, newest_wrap_sql
from server.core.seal import WRAP_MODE, wrap_key_sql
from server.knowledge.domain.content_seal import DIRECT

# A source key's address and number.
Address = tuple[str, UUID]
KeyRef = tuple[str, UUID, int]

# The directory states whose namespaces take writes: a `moving` namespace takes them for the
# length of its move's copy. A `restoring` or `dropping` one takes none
# (`content_directory.LEFT_OUT_STATES`), so no key is made there.
WRITABLE = ("active", "moving")

# Each key asked for that is not deleted, by its number, unwrapped under its wrap: NULL when
# the wrap is gone.
_READ = f"""
SELECT k.namespace, k.source_id, k.key_no,
       decrypt(k.wrapped, {wrap_key_sql("k", "generation")}, '{WRAP_MODE}') AS key
FROM unnest($2::text[], $3::uuid[], $4::smallint[]) AS m(namespace, source_id, key_no)
JOIN loom.content_source_keys k
  ON k.org = $1 AND k.namespace = m.namespace AND k.source_id = m.source_id
 AND k.key_no = m.key_no
WHERE k.wrapped IS NOT NULL
"""

# Whether the address `m` may take a key: its namespace's directory row is in a state of $4
# and its source is direct or live in the source registry. A mirrored source's key is in the
# mirror namespace, and its registry row in the parent: a source id is the org's alone.
_WRITABLE = f"""EXISTS (
    SELECT 1 FROM loom.content_namespaces d
    WHERE d.org = $1 AND d.namespace = m.namespace AND d.state = ANY($4::text[])
) AND (m.source_id = '{DIRECT}'::uuid OR EXISTS (
    SELECT 1 FROM loom.knowledge_sources s
    WHERE s.org = $1 AND s.source_id = m.source_id AND s.active AND NOT s.pending_delete
))"""

# The address's last row, keyed or keyless.
_LAST = """(
    SELECT k.org, k.key_no, k.generation, k.wrapped FROM loom.content_source_keys k
    WHERE k.org = $1 AND k.namespace = m.namespace AND k.source_id = m.source_id
    ORDER BY k.key_no DESC LIMIT 1
)"""

# A key for each writable address whose last row is keyless or missing, one past that row
# and wrapped under the org's newest wrap. Two writers making one address's key meet on the
# primary key: the second's conflict waits for the first's commit and makes none.
_MAKE = f"""
INSERT INTO loom.content_source_keys (org, namespace, source_id, key_no, generation, wrapped)
SELECT $1, m.namespace, m.source_id, coalesce(last.key_no, 0) + 1, w.generation,
       encrypt(gen_random_bytes(32), w.key, '{WRAP_MODE}')
FROM unnest($2::text[], $3::uuid[]) AS m(namespace, source_id)
CROSS JOIN LATERAL {newest_wrap_sql("$1")} AS w
LEFT JOIN LATERAL {_LAST} AS last ON true
WHERE (last.key_no IS NULL OR last.wrapped IS NULL) AND {_WRITABLE}
ORDER BY m.namespace COLLATE "C", m.source_id
ON CONFLICT DO NOTHING
"""

# The key of each writable address, its last row when that holds one, read in a statement
# after `_MAKE`'s, which sees a key another writer made meanwhile.
_SEALING = f"""
SELECT m.namespace, m.source_id, last.key_no,
       decrypt(last.wrapped, {wrap_key_sql("last", "generation")}, '{WRAP_MODE}') AS key
FROM unnest($2::text[], $3::uuid[]) AS m(namespace, source_id)
CROSS JOIN LATERAL {_LAST} AS last
WHERE last.wrapped IS NOT NULL AND {_WRITABLE}
"""

# The keys of the addresses given: cleared, the rows kept.
_CLEAR_SOURCES = """
UPDATE loom.content_source_keys SET wrapped = NULL, generation = NULL
WHERE org = $1 AND namespace = $2 AND source_id = ANY($3::uuid[]) AND wrapped IS NOT NULL
"""
_CLEAR_NAMESPACES = """
UPDATE loom.content_source_keys SET wrapped = NULL, generation = NULL
WHERE org = $1 AND namespace = ANY($2::text[]) AND wrapped IS NOT NULL
"""

# The keyless rows of the addresses given below each address's last row, which alone keeps
# its count once its keys are cleared.
_DROP_SOURCES = """
DELETE FROM loom.content_source_keys k
WHERE k.org = $1 AND k.namespace = $2 AND k.source_id = ANY($3::uuid[]) AND k.wrapped IS NULL
  AND k.key_no < (SELECT max(n.key_no) FROM loom.content_source_keys n
                  WHERE n.org = k.org AND n.namespace = k.namespace AND n.source_id = k.source_id)
"""
_DROP_NAMESPACES = """
DELETE FROM loom.content_source_keys k
WHERE k.org = $1 AND k.namespace = ANY($2::text[]) AND k.wrapped IS NULL
  AND k.key_no < (SELECT max(n.key_no) FROM loom.content_source_keys n
                  WHERE n.org = k.org AND n.namespace = k.namespace AND n.source_id = k.source_id)
"""

# A keyless row at each number given where the address has no row at or past it.
_ADVANCE = """
INSERT INTO loom.content_source_keys (org, namespace, source_id, key_no)
SELECT $1, m.namespace, m.source_id, m.key_no
FROM unnest($2::text[], $3::uuid[], $4::smallint[]) AS m(namespace, source_id, key_no)
WHERE NOT EXISTS (
    SELECT 1 FROM loom.content_source_keys k
    WHERE k.org = $1 AND k.namespace = m.namespace AND k.source_id = m.source_id
      AND k.key_no >= m.key_no
)
ORDER BY m.namespace COLLATE "C", m.source_id
ON CONFLICT DO NOTHING
"""

_SPEAKER_KEY = f"""
SELECT decrypt(k.wrapped, {wrap_key_sql("k", "generation")}, '{WRAP_MODE}') AS key
FROM loom.content_speaker_keys k WHERE k.org = $1
"""


def _addresses(addresses: Iterable[Address]) -> list[list[Any]]:
    wanted = sorted(set(addresses))
    return [[a[0] for a in wanted], [a[1] for a in wanted]]


def _unwrapped(org: str, key: Any) -> bytes:
    """A key row's bytes as its statement unwrapped them; NULL only when its wrap is gone."""
    if key is None:
        raise RuntimeError(f"the org {org} has a content shard key whose wrap is gone")
    return bytes(key)


async def read_keys(conn: Any, org: str, refs: Iterable[KeyRef]) -> dict[KeyRef, bytes]:
    """The source keys of `org` numbered as `refs` name them, unwrapped, in one read-only
    statement that makes none and takes no lock. A ref left out was erased."""
    wanted = sorted(set(refs))
    if not wanted:
        return {}
    columns = [[r[0] for r in wanted], [r[1] for r in wanted], [r[2] for r in wanted]]
    return {
        (str(r["namespace"]), r["source_id"], int(r["key_no"])): _unwrapped(org, r["key"])
        for r in await conn.fetch(_READ, org, *columns)
    }


async def writer_keys(
    conn: Any, org: str, addresses: Iterable[Address]
) -> dict[Address, tuple[int, bytes]]:
    """The key that seals new versions at each of `addresses` of `org`, with its number,
    made by Postgres where the address has none, in the transaction `conn` holds. An
    address whose namespace takes no writes or whose source is not live is left out, and
    gets no key. Its caller holds the writer leases an erasure takes before it deletes keys,
    so no delete of these keys is in flight."""
    columns = _addresses(addresses)
    if not columns[0]:
        return {}
    await lock_for_keys(conn, [org])
    await conn.execute(_MAKE, org, *columns, list(WRITABLE))
    return {
        (str(r["namespace"]), r["source_id"]): (int(r["key_no"]), _unwrapped(org, r["key"]))
        for r in await conn.fetch(_SEALING, org, *columns, list(WRITABLE))
    }


def _count(status: str) -> int:
    return int(status.rsplit(" ", 1)[-1])


async def delete_source_keys(
    conn: Any, org: str, namespace: str, source_ids: Sequence[UUID], saga: str = ""
) -> int:
    """Delete every key of the `source_ids` of `org`'s `namespace` in the transaction `conn`
    holds, keeping each address's last row as its count and deleting its rows below it, and
    mark the org owed a retirement, under `saga` when given; the keys deleted. The marking
    is the transaction's last statement (`content_keys.mark_deleted`), so the caller makes
    this call last."""
    args = (org, namespace, list(source_ids))
    n = _count(await conn.execute(_CLEAR_SOURCES, *args))
    if n:
        await conn.execute(_DROP_SOURCES, *args)
        await mark_deleted(conn, org, saga)
    return n


async def delete_namespace_keys(
    conn: Any, org: str, namespaces: Sequence[str], saga: str = ""
) -> int:
    """Delete every source key of `org`'s `namespaces`, as `delete_source_keys` does: the
    caller makes this call last in its transaction too."""
    args = (org, list(namespaces))
    n = _count(await conn.execute(_CLEAR_NAMESPACES, *args))
    if n:
        await conn.execute(_DROP_NAMESPACES, *args)
        await mark_deleted(conn, org, saga)
    return n


async def advance_key_numbers(conn: Any, org: str, highest: Mapping[Address, int]) -> None:
    """After a point-in-time restore of the cell's Postgres, a keyless row at the highest
    number a shard head names at each address of `org` that has no row that far, so the
    next key there takes a number no lost key had. The namespaces are `restoring`, so no
    writer makes a key meanwhile."""
    wanted = sorted(highest.items())
    if not wanted:
        return
    await conn.execute(
        _ADVANCE,
        org,
        [a[0] for a, _ in wanted],
        [a[1] for a, _ in wanted],
        [n for _, n in wanted],
    )


async def speaker_key(conn: Any, org: str) -> bytes | None:
    """`org`'s speaker key, unwrapped, for one batch or step (`content_seal.SpeakerKey`);
    None when the org has no content directory row, so no shard holds a turn of it."""
    row = await conn.fetchrow(_SPEAKER_KEY, org)
    return None if row is None else _unwrapped(org, row["key"])
