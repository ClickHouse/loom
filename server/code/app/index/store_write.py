"""A member's chunk writes into its multi-branch repository's store: adopt or write.

A branch of a single-branch repository writes its chunk rows under its own namespace,
as before. A member of a store writes its own rows only, in loom.code_chunk_members:
which store chunk it holds, with its own lines, kind and indexed commit. A chunk the
store already holds, and may be adopted, costs the member that row alone: no chunk
row, no vector, no embed. A chunk the store lacks is written there once, under the
store's lease after a re-check, and then named by the member's row.

Adoption-only: a member's writer never writes a new version of an existing store row.
A moved chunk moves the member's row; a chunk the file no longer has tombstones the
member's row; the store row stays until the sweep or a release finds nobody names it.

The publication contract (`store_sweep`): the writer pins the file's path (an intent)
before it reads whether a row exists, and a row at or below an open generation's mark
that the member does not already name is treated as absent and written fresh, above
the mark, so a reclaim never deletes what a writer adopted.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from server.code.app.index.store_control import code_store_control
from server.code.domain.index import stores
from server.code.store.index.store_reclaim import Mark

# The columns of a member row (loom.code_chunk_members).
MEMBER_COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "store",
    "path",
    "chunk_id",
    "content_hash",
    "start_line",
    "end_line",
    "kind",
    "doc_lines",
    "indexed_commit",
    "tombstoned_at",
    "version",
)


@dataclass
class Adoption:
    """What a member found in its store for one file's new chunks: the store, the ids
    it may adopt, and the generation it read them under."""

    store: str
    adoptable: set[str] = field(default_factory=set)
    mark: Mark = field(default_factory=Mark)


def member_row(
    org: str,
    namespace: str,
    store: str,
    row: dict[str, Any],
    *,
    tombstoned: bool = False,
) -> dict[str, Any]:
    """A member row naming the chunk `row` describes (a chunk row or a member row):
    its key, its hash and the member's own lines, kind and commit."""
    from server.core.datetimes import naive_utc_now

    return {
        "org": org,
        "namespace": namespace,
        "store": store,
        "path": str(row["path"]),
        "chunk_id": str(row["chunk_id"]),
        "content_hash": str(row.get("content_hash") or ""),
        "start_line": int(row.get("start_line") or 0),
        "end_line": int(row.get("end_line") or 0),
        "kind": str(row.get("kind") or "other"),
        "doc_lines": [int(n) for n in (row.get("doc_lines") or ())],
        "indexed_commit": str(row.get("indexed_commit") or ""),
        "tombstoned_at": naive_utc_now() if tombstoned else None,
        "version": time.time_ns(),
    }


async def adoption(
    repo: Any, org: str, ns: str, path: str, model: str, ids: list[str]
) -> Adoption | None:
    """None for a namespace that holds its own chunk rows. For a member: pin `path` in
    its store, then the ids of `ids` the store holds under `model` and the member may
    adopt (`store_sweep.adoptable`)."""
    store = stores.store_of(org, ns)
    if not store:
        return None
    await code_store_control(repo).pin_paths(org, store, [path])
    out = Adoption(store=store)
    if ids:
        out.mark = await repo.store_mark(org, store)
        versions = await repo.store_row_versions(org, store, path, model, ids)
        out.adoptable = _adoptable(versions, out.mark)
    return out


def _adoptable(versions: dict[str, int], mark: Mark) -> set[str]:
    from server.code.app.index.store_sweep import adoptable

    return {cid for cid, v in versions.items() if adoptable(v, mark, named_by_member=False)}


async def write_chunk_rows(
    repo: Any,
    org: str,
    ns: str,
    *,
    path: str,
    model: str,
    fresh: Sequence[dict[str, Any]] = (),
    moved: Sequence[dict[str, Any]] = (),
    tombstones: Sequence[dict[str, Any]] = (),
    adopted: Sequence[dict[str, Any]] = (),
) -> None:
    """Write one file's chunk changes. For a namespace with its own content: every row
    into loom.code_chunks, as before (`adopted` is then empty). For a member: `fresh`
    rows not in the store are written there under its lease after a re-check (a row
    another writer landed meanwhile is adopted instead); then the member rows: one per
    fresh and adopted chunk, the moved ones with their new lines, the gone ones
    tombstoned. A store row is never re-versioned here."""
    store = stores.store_of(org, ns)
    if not store:
        await repo.insert_rows("code_chunks", [*fresh, *moved, *tombstones])
        return
    named = list(adopted)
    if fresh:
        named.extend(await _write_fresh(repo, org, store, path, model, fresh))
    rows = [member_row(org, ns, store, r) for r in [*named, *moved]]
    rows += [member_row(org, ns, store, r, tombstoned=True) for r in tombstones]
    if rows:
        await repo.insert_rows("code_chunk_members", rows)


async def _write_fresh(
    repo: Any, org: str, store: str, path: str, model: str, fresh: Sequence[dict[str, Any]]
) -> Sequence[dict[str, Any]]:
    """Under the store's lease: re-read which fresh chunks the store holds now, adopt
    those, write the others as store rows. Returns every fresh row (the member names
    them all)."""
    ids = sorted({str(r["chunk_id"]) for r in fresh})
    async with code_store_control(repo).store_lock(org, store):
        mark = await repo.store_mark(org, store)
        landed = _adoptable(await repo.store_row_versions(org, store, path, model, ids), mark)
        rows = [{**r, "namespace": store} for r in fresh if str(r["chunk_id"]) not in landed]
        if rows:
            await repo.insert_rows("code_chunks", rows)
    return fresh
