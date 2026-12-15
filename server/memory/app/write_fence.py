"""A write never lands beneath a delete, or a copy of the row it replaces, that committed
before it.

memory.set and memory.bulk_set draw a row's version (wall-clock nanoseconds) when the
write begins, then embed. A delete of the key that commits during the embed draws a
higher version, and its tombstone would hide the write that finished after it. Right
before the insert, when every committed version of a key above the rows' versions is a
delete's tombstone, the rows below the newest one move just above it, and every row
keeps its order without any moving down; their embedding rows follow. A write whose
version is above the tombstone's by more than the spread below stays above them, and a
write the key had moved past before the delete (a later version came and went) is not
brought back. A blacklist sweep's tombstone is not a delete: a write it caught stays
under it.

memory.delete_version names a version, so a write after it stays whichever lands first.
A plain write takes no key lock, so a delete_version can tombstone the key after the
fence read and before the insert. Right after the insert, a row that sits under such a
tombstone (one aimed at an older version) is written again above it.

A copy of the row the write replaces is passed over the same way, before the insert and
after it. memory.apply's label and demotion and the other writes that carry a row's value
forward draw their version when they run and check the head they copy, which a write
still embedding has not replaced yet: the copy would land above the write and serve the
value the write replaced. A committed version that differs from the live row the write
read only in the columns the write replaces from its own input whatever it read
(`reads.COPY_FREE_COLUMNS`: the tags and confidence a label or demotion changes) counts as a
delete's tombstone here, for a write whose newest row changes that value, conditional or
not. One that keeps the value but changed anything else the write would carry forward or
must not overwrite unseen (a pin, a lock, an expiry, a status, entities) refuses the write
before its insert with a retryable 503, which stores nothing, so the retry reads it, as
under Postgres; one that lands after the insert leaves the write under it. A later write
restating the value read cannot be told from a copy. A version with another value is a
concurrent write: the later-drawn one wins.

On the ClickHouse authority only: under Postgres the callers skip both lifts. The commit
locks the key's head and refuses a write whose head moved since it was read (a delete, a
delete_version, a tombstone over a key it found empty too, a copy of the value it
replaces: `pg_memory.write_recheck`), so the write starts over with a version drawn after
it, and ClickHouse holds only what has been published (storage-authority.md,
"Publication"), so a read of it could not fence a write anyway.
"""

from __future__ import annotations

import logging
import zlib
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException

from server.core.hashing import hash_text
from server.memory.api.models_bulk import MAX_BULK_ENTRIES
from server.memory.store.pg_memory import ContendedBeforeCommitError
from server.observability import degradations

log = logging.getLogger(__name__)

# A lifted row sits within this many nanoseconds above the tombstone (plus one per row of
# its key in the batch), offset by a hash of its own id and drawn version so two writes
# lifted over one delete rarely share a version, whatever the clock's resolution.
LIFT_SPREAD_NS = 1_000
# How far above the tombstone a lifted row can reach: the spread, plus one per further row
# of its key in a batch.
LIFT_BAND_NS = LIFT_SPREAD_NS + MAX_BULK_ENTRIES

Key = tuple[str, str, str, str]


def _key(row: dict[str, Any]) -> Key:
    return (row["agent"], row["user_id"], row["session_id"], row["memory_key"])


Above = list[tuple[int, bool, int, tuple[str, int] | None]]


def _replaced(rows: list[dict[str, Any]], read: Mapping[str, Any] | None) -> Any:
    """The live row one key's `rows` replace (`read`, by memory key) when the newest of
    them changes its value, else None: a copy of a value the write ends on takes nothing
    from it. A row read without a hash is not compared."""
    row = (read or {}).get(str(rows[0]["memory_key"]))
    if row is None or row.tombstoned_at is not None:
        return None
    sha = hash_text(row.content_sha256)
    newest = max(rows, key=lambda r: int(r["version"]))
    return row if len(sha) == 64 and newest.get("content_sha256") != sha else None


def _kind(deleted: bool, live: tuple[str, int] | None, replaced: Any, versions: Above) -> str:
    """A committed version above a write: 'delete' for a delete's tombstone, 'copy' for a
    live version that differs from the row the write replaces (`_replaced`) only in
    COPY_FREE_COLUMNS, 'guarded' for one that keeps its value but changed more (or whose
    read version is not in `versions`), and 'other' for any other."""
    if deleted:
        return "delete"
    if replaced is None or live is None or live[0] != hash_text(replaced.content_sha256):
        return "other"
    read = [kept for v, _d, _t, kept in versions if v == int(replaced.version) and kept]
    return "copy" if read and read[0][1] == live[1] else "guarded"


async def _committed_above(
    org: str,
    namespace: str,
    memory_rows: list[dict[str, Any]],
    replaced: dict[Key, Any],
    ch: Any,
) -> dict[Key, Above] | None:
    """`versions_above` for the rows and the versions of the rows they replace, or None
    (and a noted degradation) when it fails: the fence must not fail the write it
    guards."""
    import server.memory.store as memory_repo

    read = [(*key, int(row.version)) for key, row in replaced.items() if row is not None]
    try:
        return await memory_repo.versions_above(org, namespace, memory_rows, read=read, ch=ch)
    except Exception as e:  # noqa: BLE001 — the fence must not fail the write it guards
        degradations.partial("write_fence", "versions_kept", e)
        log.warning("write fence: committed versions unread, rows keep their versions: %s", e)
        return None


def _by_key(
    memory_rows: list[dict[str, Any]], read: Mapping[str, Any] | None
) -> tuple[dict[Key, list[dict[str, Any]]], dict[Key, Any]]:
    """The rows of each key, and the live row each key's rows replace (`_replaced`)."""
    by_key: dict[Key, list[dict[str, Any]]] = {}
    for row in memory_rows:
        by_key.setdefault(_key(row), []).append(row)
    return by_key, {key: _replaced(rows, read) for key, rows in by_key.items()}


def _lift(
    rows: list[dict[str, Any]],
    embedding_rows: list[dict[str, Any]],
    tombstone: int,
    lifted: dict[tuple[str, int], int],
) -> None:
    """Move the rows of one key under `tombstone` just above it, in their own order, without
    moving any row down; their embedding rows follow."""
    ordered = sorted(rows, key=lambda r: int(r["version"]))
    lowest = int(ordered[0]["version"])
    spread = zlib.crc32(f"{ordered[0]['memory_id']}:{lowest}".encode()) % LIFT_SPREAD_NS
    floor = tombstone + 1 + spread
    previous = 0
    for row in ordered:
        old = int(row["version"])
        new = max(old if old > tombstone else floor, previous + 1)
        previous = new
        if new == old:
            continue
        row["version"] = new
        for vec in embedding_rows:
            if _key(vec) == _key(row) and int(vec["version"]) == old:
                vec["version"] = new
        lifted[(row["memory_key"], old)] = new


async def lift_above_deletes(
    org: str,
    namespace: str,
    memory_rows: list[dict[str, Any]],
    embedding_rows: list[dict[str, Any]],
    *,
    conditional: bool = False,
    read: Mapping[str, Any] | None = None,
    ch: Any = None,
) -> dict[tuple[str, int], int]:
    """Before the insert: new versions for the rows of each key whose committed versions
    above them are all delete tombstones or copies of the live row they replace (`read`,
    by memory key; `_kind`), just above the newest, in the rows' own order; their
    embedding rows follow. (memory_key, old version) → new, for each row moved. A
    `conditional` write (its precondition read the row the delete removed) is refused
    instead (409), and a write under a version that keeps the replaced value but changed
    more than a copy may is refused with a retryable 503 (ContendedBeforeCommitError)."""
    by_key, replaced = _by_key(memory_rows, read)
    committed = await _committed_above(org, namespace, memory_rows, replaced, ch)
    lifted: dict[tuple[str, int], int] = {}
    if not committed:
        return lifted
    for key, rows in by_key.items():
        lowest = min(int(r["version"]) for r in rows)
        versions = committed.get(key, [])
        above = [
            (v, _kind(d, live, replaced[key], versions))
            for v, d, _t, live in versions
            if v > lowest
        ]
        kinds = {kind for _v, kind in above}
        if not kinds or "other" in kinds:
            continue
        if "guarded" in kinds:
            raise ContendedBeforeCommitError(
                f"{key[3]!r} was changed in place during this write; send it again"
            )
        if conditional and "delete" in kinds:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "PRECONDITION_FAILED",
                    "message": "the key was deleted after the if_match_sha256 check",
                },
            )
        _lift(rows, embedding_rows, above[0][0], lifted)
    return lifted


async def lift_after_insert(
    org: str,
    namespace: str,
    memory_rows: list[dict[str, Any]],
    embedding_rows: list[dict[str, Any]],
    *,
    read: Mapping[str, Any] | None = None,
    ch: Any = None,
) -> dict[tuple[str, int], int]:
    """After the insert: the rows of each key that sit only under memory.delete_version
    tombstones, each aimed at a version older than the rows, and copies of the live row
    they replace (`read`, by memory key; `_kind`), are written again just above the
    newest (their embedding rows too), and the rows given carry the new versions.
    (memory_key, old version) → new, for each row written again."""
    import server.memory.store as memory_repo

    by_key, replaced = _by_key(memory_rows, read)
    committed = await _committed_above(org, namespace, memory_rows, replaced, ch)
    lifted: dict[tuple[str, int], int] = {}
    if not committed:
        return lifted
    for key, rows in by_key.items():
        lowest = min(int(r["version"]) for r in rows)
        # The batch's own rows are in by now: the key's other versions decide.
        own = {int(r["version"]) for r in rows}
        versions = committed.get(key, [])
        above = [a for a in versions if a[0] > lowest and a[0] not in own]
        if above and all(
            (d and 0 < t < lowest) or _kind(d, live, replaced[key], versions) == "copy"
            for _v, d, t, live in above
        ):
            _lift(rows, embedding_rows, above[0][0], lifted)
    if not lifted:
        return lifted
    moved = set(lifted.values())
    await memory_repo.insert_memory_versions(
        [r for r in memory_rows if r["version"] in moved], ch=ch
    )
    # Each copy through the builder, as every embedding write is: the rows were built by it.
    lifted_vectors = [
        memory_repo.build_embedding_row(**v) for v in embedding_rows if v["version"] in moved
    ]
    if lifted_vectors:
        await memory_repo.insert_embedding_rows(lifted_vectors, ch=ch)
    return lifted
