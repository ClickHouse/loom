"""The statements on the keys content shards seal under, under the Postgres authority: the
source keys of `loom.content_source_keys` and the org's speaker key in
`loom.content_speaker_keys` (docs/architecture/storage-authority.md, "Content shard keys").

A request reads its keys by number (`read_keys`), the embedding drain those of several orgs
at once (`read_org_keys`), and a writer's batch gets the key that seals its new versions,
made where there is none (`writer_keys`), reading them with the keys it opens and its
namespace's holds in one statement (`batch_keys`). A deleted key that an active legal hold
keeps is read through the hold's row of it (`hold_keys`). A caller holds the keys for its
batch or request alone: nothing here keeps one. ClickHouse-only and Loom Lite never call
this module.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from server.core.content_keys import lock_for_keys, mark_deleted, newest_wrap_sql
from server.core.listed_names import quoted_name
from server.core.seal import WRAP_MODE, wrap_key_sql
from server.knowledge.domain.content_seal import DIRECT, DocumentKey, SourceKey, SpeakerKey
from server.knowledge.domain.legal_holds import MAX_ACTIVE_HOLDS
from server.knowledge.store.hold_keys import held_source_key_sql
from server.knowledge.store.pg_legal_holds import row_from_json

# A source key's address and number.
Address = tuple[str, UUID]
SourceKeyRef = tuple[str, UUID, int]

# The directory states whose namespaces take writes: a `moving` namespace takes them for the
# length of its move's copy. A `restoring` or `dropping` one takes none
# (`content_directory.LEFT_OUT_STATES`), so no key is made there.
WRITABLE = ("active", "moving")


def _opened_sql(org_sql: str) -> str:
    """The key `m` names of org `org_sql`, unwrapped under its wrap while it is stored (NULL
    when the wrap is gone), else through the row of an active legal hold that keeps it; no
    row when neither."""
    return f"""JOIN LATERAL (
    SELECT 0 AS o, decrypt(k.wrapped, {wrap_key_sql("k", "generation")}, '{WRAP_MODE}') AS key
    FROM loom.content_source_keys k
    WHERE k.org = {org_sql} AND k.namespace = m.namespace AND k.source_id = m.source_id
      AND k.key_no = m.key_no AND k.wrapped IS NOT NULL
    UNION ALL
    SELECT 1, held.key FROM (SELECT {held_source_key_sql(org_sql)} AS key) AS held
    WHERE held.key IS NOT NULL
    ORDER BY 1
    LIMIT 1
) AS opened ON true"""


# Each key of org $1 asked for that is stored or held, by its number.
_READ = f"""
SELECT m.namespace, m.source_id, m.key_no, opened.key
FROM unnest($2::text[], $3::uuid[], $4::smallint[]) AS m(namespace, source_id, key_no)
{_opened_sql("$1")}
"""

# `_READ` for keys of several orgs: each asked for by its org, its address and its number.
_READ_ORGS = f"""
SELECT m.org, m.namespace, m.source_id, m.key_no, opened.key
FROM unnest($1::text[], $2::text[], $3::uuid[], $4::smallint[])
     AS m(org, namespace, source_id, key_no)
{_opened_sql("m.org")}
"""

# Whether the address `m` may take a key, the source's condition left open: its namespace's
# directory row is in a state of $4 and its source is direct or in the source registry. A
# mirrored source's key is in the mirror namespace, and its registry row in the parent: a
# source id is the org's alone.
_IN_REGISTRY = f"""EXISTS (
    SELECT 1 FROM loom.content_namespaces d
    WHERE d.org = $1 AND d.namespace = m.namespace AND d.state = ANY($4::text[])
) AND (m.source_id = '{DIRECT}'::uuid OR EXISTS (
    SELECT 1 FROM loom.knowledge_sources s
    WHERE s.org = $1 AND s.source_id = m.source_id"""
# A writer's: a source live in the registry.
_WRITABLE = f"{_IN_REGISTRY} AND s.active AND NOT s.pending_delete\n))"
# The content tier's cutover's: any registered source, so the removal of an inactive source
# or one being deleted reaches the documents copied under its key.
_REGISTERED = f"{_IN_REGISTRY}\n))"

# The address's last row, keyed or keyless.
_LAST = """(
    SELECT k.org, k.key_no, k.generation, k.wrapped FROM loom.content_source_keys k
    WHERE k.org = $1 AND k.namespace = m.namespace AND k.source_id = m.source_id
    ORDER BY k.key_no DESC LIMIT 1
)"""

# `_MAKE_HEAD` + `_WRITABLE` or `_REGISTERED` + `_MAKE_TAIL`: a key for each address that
# condition admits whose last row is keyless or missing, one past that row and wrapped under
# the org's newest wrap. Two writers making one address's key meet on the primary key: the
# second's conflict waits for the first's commit and makes none.
_MAKE_HEAD = f"""
INSERT INTO loom.content_source_keys (org, namespace, source_id, key_no, generation, wrapped)
SELECT $1, m.namespace, m.source_id, coalesce(last.key_no, 0) + 1, w.generation,
       encrypt(gen_random_bytes(32), w.key, '{WRAP_MODE}')
FROM unnest($2::text[], $3::uuid[]) AS m(namespace, source_id)
CROSS JOIN LATERAL {newest_wrap_sql("$1")} AS w
LEFT JOIN LATERAL {_LAST} AS last ON true
WHERE (last.key_no IS NULL OR last.wrapped IS NULL) AND"""
_MAKE_TAIL = """
ORDER BY m.namespace COLLATE "C", m.source_id
ON CONFLICT DO NOTHING
"""
_MAKE = f"{_MAKE_HEAD} {_WRITABLE}{_MAKE_TAIL}"
_MAKE_REGISTERED = f"{_MAKE_HEAD} {_REGISTERED}{_MAKE_TAIL}"

# `_SEALING_HEAD` + `_WRITABLE` or `_REGISTERED`: the key of each address that condition
# admits, its last row when that holds one, read in a statement after `_MAKE`'s, which sees
# a key another writer made meanwhile.
_SEALING_HEAD = f"""
SELECT m.namespace, m.source_id, last.key_no,
       decrypt(last.wrapped, {wrap_key_sql("last", "generation")}, '{WRAP_MODE}') AS key
FROM unnest($2::text[], $3::uuid[]) AS m(namespace, source_id)
CROSS JOIN LATERAL {_LAST} AS last
WHERE last.wrapped IS NOT NULL AND"""
_SEALING = f"{_SEALING_HEAD} {_WRITABLE}\n"
_SEALING_REGISTERED = f"{_SEALING_HEAD} {_REGISTERED}\n"

# The keys given, cleared, the rows kept: of the sources $2 in every namespace, or of the
# namespaces $2.
_CLEAR_SOURCES = """
UPDATE loom.content_source_keys SET wrapped = NULL, generation = NULL
WHERE org = $1 AND source_id = ANY($2::uuid[]) AND wrapped IS NOT NULL
"""
_CLEAR_NAMESPACES = """
UPDATE loom.content_source_keys SET wrapped = NULL, generation = NULL
WHERE org = $1 AND namespace = ANY($2::text[]) AND wrapped IS NOT NULL
"""

# The keyless rows of the addresses given below each address's last row, which alone keeps
# its count once its keys are cleared.
_DROP_SOURCES = """
DELETE FROM loom.content_source_keys k
WHERE k.org = $1 AND k.source_id = ANY($2::uuid[]) AND k.wrapped IS NULL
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


# A content writer's batch's one key statement: the key that seals new versions at each
# address that has one ($2, $3), the key of each stored version it opens by number ($5, $6,
# $7), the active holds of the namespace whose holds keep its documents ($8), one more than
# a build takes so the writer sees too many, and the org's speaker key when asked ($9).
_BATCH = f"""
(SELECT 'seal' AS kind, m.namespace, m.source_id, last.key_no::integer AS key_no,
        decrypt(last.wrapped, {wrap_key_sql("last", "generation")}, '{WRAP_MODE}') AS key,
        NULL::text AS hold
 FROM unnest($2::text[], $3::uuid[]) AS m(namespace, source_id)
 CROSS JOIN LATERAL {_LAST} AS last
 WHERE last.wrapped IS NOT NULL AND {_WRITABLE})
UNION ALL
(SELECT 'read', m.namespace, m.source_id, m.key_no::integer, opened.key, NULL::text
 FROM unnest($5::text[], $6::uuid[], $7::smallint[]) AS m(namespace, source_id, key_no)
 {_opened_sql("$1")})
UNION ALL
(SELECT 'hold', NULL::text, NULL::uuid, NULL::integer, NULL::bytea, row_to_json(h)::text
 FROM loom.legal_holds h
 WHERE h.org = $1 AND h.namespace = $8 AND h.state = 'active'
 LIMIT {MAX_ACTIVE_HOLDS + 1})
UNION ALL
(SELECT 'speaker', NULL::text, NULL::uuid, NULL::integer,
        decrypt(k.wrapped, {wrap_key_sql("k", "generation")}, '{WRAP_MODE}'), NULL::text
 FROM loom.content_speaker_keys k WHERE k.org = $1 AND $9::boolean)
"""


@dataclass(frozen=True)
class BatchKeys:
    """What a writer's batch read in its key statement: the sealing key and its number at
    each address that has one, the keys of the stored versions it opens, by number, the
    active hold rows of its namespace (as `pg_legal_holds.row_from_json` gives them) and the
    org's speaker key when it asked for it; then the document key a legal hold's `held_keys`
    row keeps of each stored version it opens whose source key is gone, by (doc_key,
    content_version)."""

    sealing: dict[Address, tuple[int, SourceKey]]
    read: dict[SourceKeyRef, SourceKey]
    holds: list[dict[str, Any]]
    held: dict[tuple[bytes, int], DocumentKey] = field(default_factory=dict)
    speaker: SpeakerKey | None = None


async def batch_keys(
    conn: Any,
    org: str,
    addresses: Iterable[Address],
    refs: Iterable[SourceKeyRef],
    holds_namespace: str,
    *,
    speaker: bool = False,
) -> BatchKeys:
    """A content writer's batch's keys and holds, and the org's speaker key if `speaker`, in
    one read-only statement that makes no key and takes no lock (`_BATCH`). An address with
    no key yet is left out: the writer makes it with `writer_keys`, on the first batch that
    writes there. A ref left out was erased. Its caller holds the writer lease an erasure
    takes before it deletes keys."""
    columns = _addresses(addresses)
    wanted = sorted(set(refs))
    rows = await conn.fetch(
        _BATCH,
        org,
        *columns,
        list(WRITABLE),
        [r[0] for r in wanted],
        [r[1] for r in wanted],
        [r[2] for r in wanted],
        holds_namespace,
        speaker,
    )
    sealing: dict[Address, tuple[int, SourceKey]] = {}
    read: dict[SourceKeyRef, SourceKey] = {}
    holds: list[dict[str, Any]] = []
    speaker_key = None
    for r in rows:
        if r["kind"] == "hold":
            holds.append(row_from_json(str(r["hold"])))
        elif r["kind"] == "speaker":
            speaker_key = SpeakerKey(_unwrapped(org, r))
        elif r["kind"] == "seal":
            address = (str(r["namespace"]), r["source_id"])
            sealing[address] = (int(r["key_no"]), SourceKey(_unwrapped(org, r)))
        else:
            ref = (str(r["namespace"]), r["source_id"], int(r["key_no"]))
            read[ref] = SourceKey(_unwrapped(org, r))
    return BatchKeys(sealing, read, holds, speaker=speaker_key)


def _addresses(addresses: Iterable[Address]) -> list[list[Any]]:
    wanted = sorted(set(addresses))
    return [[a[0] for a in wanted], [a[1] for a in wanted]]


def _unwrapped(org: str, row: Any) -> bytes:
    """A key row's bytes as its statement unwrapped them; NULL only when its wrap is gone."""
    if row["key"] is None:
        raise RuntimeError(f"the org {quoted_name(org)} has a content shard key whose wrap is gone")
    return bytes(row["key"])


async def read_keys(
    conn: Any, org: str, refs: Iterable[SourceKeyRef]
) -> dict[SourceKeyRef, SourceKey]:
    """The source keys of `org` numbered as `refs` name them, in one read-only statement
    that makes none and takes no lock, a deleted key an active legal hold keeps included. A
    ref left out was erased, and no hold keeps it."""
    wanted = sorted(set(refs))
    if not wanted:
        return {}
    columns = [[r[0] for r in wanted], [r[1] for r in wanted], [r[2] for r in wanted]]
    rows = await conn.fetch(_READ, org, *columns)
    return {
        (str(r["namespace"]), r["source_id"], int(r["key_no"])): SourceKey(_unwrapped(org, r))
        for r in rows
    }


async def read_org_keys(
    conn: Any, refs: Iterable[tuple[str, str, UUID, int]]
) -> dict[tuple[str, str, UUID, int], SourceKey]:
    """`read_keys` for the keys of several orgs, each ref (org, namespace, source, number),
    in one read-only statement: the embedding drain's batch, whose chunks are of many orgs.
    A ref left out was erased, and no hold keeps it."""
    wanted = sorted(set(refs))
    if not wanted:
        return {}
    columns = [[r[i] for r in wanted] for i in range(4)]
    rows = await conn.fetch(_READ_ORGS, *columns)
    return {
        (str(r["org"]), str(r["namespace"]), r["source_id"], int(r["key_no"])): SourceKey(
            _unwrapped(str(r["org"]), r)
        )
        for r in rows
    }


async def live_keys(conn: Any, org: str, namespace: str) -> list[tuple[UUID, int]]:
    """(source_id, key_no) of each source key of `namespace` still stored: what the hold
    rule reads as the keys that still open their versions."""
    rows = await conn.fetch(
        "SELECT source_id, key_no FROM loom.content_source_keys "
        "WHERE org = $1 AND namespace = $2 AND wrapped IS NOT NULL",
        org,
        namespace,
    )
    return [(r["source_id"], int(r["key_no"])) for r in rows]


async def writer_keys(
    conn: Any, org: str, addresses: Iterable[Address], *, registered: bool = False
) -> dict[Address, tuple[int, SourceKey]]:
    """The key that seals new versions at each of `addresses` of `org`, with its number,
    made by Postgres where the address has none, in the transaction `conn` holds. An
    address whose namespace takes no writes or whose source is not live is left out, and
    gets no key; with `registered` (the content tier's cutover) a source the registry holds
    inactive or being deleted gets its key too, and so does a namespace the cutover's
    rebuild of a lost shard restores. Its caller holds the writer leases an erasure takes
    before it deletes keys, so no delete of these keys is in flight."""
    columns = _addresses(addresses)
    if not columns[0]:
        return {}
    make, sealing = (_MAKE_REGISTERED, _SEALING_REGISTERED) if registered else (_MAKE, _SEALING)
    states = [*WRITABLE, "restoring"] if registered else list(WRITABLE)
    await lock_for_keys(conn, [org])
    await conn.execute(make, org, *columns, states)
    rows = await conn.fetch(sealing, org, *columns, states)
    return {
        (str(r["namespace"]), r["source_id"]): (int(r["key_no"]), SourceKey(_unwrapped(org, r)))
        for r in rows
    }


def _count(status: str) -> int:
    return int(status.rsplit(" ", 1)[-1])


async def delete_source_keys(
    conn: Any, org: str, source_ids: Sequence[UUID], saga: str = ""
) -> int:
    """Delete every key of `org`'s `source_ids`, in whichever namespace (its own, a mirror),
    in the transaction `conn` holds, keeping each address's last row as its count and
    deleting its rows below it, and mark the org owed a retirement, under `saga` when given;
    the keys deleted. A source id is the org's alone; `DIRECT` is every namespace's, so its
    keys go with their namespace (`delete_namespace_keys`). The marking is the transaction's
    last statement (`content_keys.mark_deleted`), so the caller makes this call last."""
    if DIRECT in source_ids:
        raise ValueError("a namespace's direct-write key goes with its namespace")
    args = (org, list(source_ids))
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


async def speaker_key(conn: Any, org: str) -> SpeakerKey | None:
    """`org`'s speaker key, for one batch or step; None when the org has no content
    directory row, so no shard holds a turn of it."""
    row = await conn.fetchrow(_SPEAKER_KEY, org)
    return None if row is None else SpeakerKey(_unwrapped(org, row))
