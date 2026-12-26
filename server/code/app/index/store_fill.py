"""Holding an index with rows of its own in its repository's store.

Once a repository has a shared branch, an index of it with rows of its own that is neither
pinned nor restricted is held in the store too, so that all the branches are peers in one place
and the index can switch to the store later without being removed and indexed again. The ingest
pass of the index copies it in batches of files (`fill_when_owed`):

1. The pass holds the entry's refresh lease for the copy (`ingest_pass`), and claims the index
   with a lease of its own (`entry_lock.copy_lease_name`) for the copy's batches. Under it it
   reads what the copy depends on: the marker and the registry row. Pinned, restricted,
   shared, gone or being erased, it is not copied; the marker it copies from is the one read
   under the claim (`grants.granted`), and what was read before it is a hint that nothing is
   owed. While the pass holds the refresh lease `code.repo.remove`, `remove_all`,
   `set_access` and `pin` on the index wait for it (`grants.refresh_claim`), the freeing
   leaves the index's marker and member rows alone (`store_sweep`), and an erasure waits
   (`erasing`).
2. A batch is the files whose newest chunk row (live or tombstoned, in every chunk table
   without the prefix twins) is newer than the marker, the oldest first; files of one version
   are not split. It writes as any write does: the member rows, with a tombstone for each chunk
   a file lost, then the store rows, copied inside ClickHouse per model under the id made from
   the store's name. A row without a vector does not replace an embedded one: the version of a
   store row says so (`content_store.ranked_version`).
3. The claim is renewed and the batch copied, in groups of whole files, one `_page` each. A batch
   that finishes moves the marker to its newest version, kept in `loom.code_index_state`, and
   the size stays. A chunk's ordinal among its file's repeats is found from its own id, up to a
   bound (`_ORDINALS`); a chunk none of them gives is left out, logged, and holds nothing.
   The writes are fenced by the claim, which stops them half its TTL after the
   last renewal: a batch that runs out sets the size to 80% of the files its groups got done, at
   least one, and the same claim, which a renewal still takes, copies again from the marker;
   a file copied twice gives the same rows. A refused renewal, a first group that runs out, or any
   other error ends the copy for this pass and leaves the rest to the next one. The claim is
   released when no file is newer than the marker. The size is kept in memory.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from server.code.app.index import erasing, grants
from server.code.app.index import repo_registry as reg
from server.code.app.index.entry_lock import (
    EntryLockHeld,
    EntryLockLost,
    copy_lease_name,
    fenced,
)
from server.code.app.index.pass_budget import PassBudget
from server.code.domain.extract.lang_reference import UNEMBEDDED_BY_DESIGN
from server.code.domain.index import content_stores, repos
from server.code.store.index import content_store
from server.code.store.index.base import _fenced
from server.code.store.index.prefix_twin import fill_twin, is_prefix_twin
from server.code.store.index.rows import version_now
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.vectors.code_tables import mapping

logger = logging.getLogger("loom.code_index.store_fill")

MARKER_KEY = content_stores.COPY_MARKER_KEY
_FILES = 1000  # the files of a first batch; the rule brings it down, so an index that fits
# in 90 seconds is copied in few batches, each of which pays one scan for the next
_GROUP = 10  # the files one `_page` writes, so that a batch that runs out knows what got done
_COPY = 500  # chunks a copy statement names
_ORDINALS = 1000  # the repeats of one chunk in one file whose ordinal is looked for


def store_of(cfg: Any) -> str:
    """The store `cfg` is held in: its repository's, when `cfg` has rows of its own, is not
    pinned or restricted and the repository has a shared branch (a registry row's or an
    operator entry's); "" otherwise. Whether it shares is the route decided for it now: the
    `cfg` of a pass may be older."""
    if cfg.pinned or cfg.classification == "restricted" or _shares(cfg):
        return ""
    if not repos.shares_store(cfg.org, cfg.repo):
        return ""
    return content_stores.store_namespace(cfg.org, cfg.repo)


def _shares(cfg: Any) -> bool:
    """Whether `cfg` reads a store already (no I/O)."""
    return bool(cfg.content_store or repos.content_store_of(cfg.org, cfg.namespace))


async def _newest(repo: Any, org: str, ns: str, tables: list[str]) -> int:
    """The newest version among `ns`'s own chunk rows in `tables`, tombstones included, without
    the prefix twins', which are filled from the others."""
    newest = 0
    for table in tables:
        row = await repo._ch.query_one(
            f"SELECT max(version) AS v FROM {table} WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND embedding_model NOT IN {twins:Array(String)}",
            {"org": org, "ns": ns, "twins": content_store.twin_labels()},
        )
        newest = max(newest, int(row["v"] or 0) if row else 0)
    return newest


async def fill_when_owed(cfg: Any, repo: Any, budget: PassBudget) -> None:
    """The copy, when rows are newer than its marker, until the pass budget is spent. Never
    raises: the pass goes on."""
    if not store_of(cfg):
        return
    org, ns = cfg.org, cfg.namespace
    twins = [label for label in mapping() if is_prefix_twin(label)]
    try:
        # The table of a model whose mapping was removed too: the marker passes its rows as well.
        tables = await content_store.store_tables(repo._ch, with_text=True)
        # The marker would pass a row a lagging replica does not have yet, and no later pass
        # would copy it.
        with sequential_reads():
            # A hint, never an input: the copy starts from what the claim reads.
            if not await repo.get_state(org, ns, "git_head") or int(
                await repo.get_state(org, ns, MARKER_KEY) or 0
            ) >= await _newest(repo, org, ns, tables):
                return
            async with grants.granted(
                org,
                ns,
                copy_lease_name(org, ns),
                lambda: _conditions(cfg, repo),
                _refusal,
                fence=False,  # the copy renews it and fences each batch itself
                renew=False,
            ) as grant:
                await _copy(cfg, repo, grant.lease, budget, tables, twins, grant.values.marker)
    except EntryLockHeld:
        logger.info("%s/%s is being copied or changed elsewhere; the copy goes on later", org, ns)
    except grants.Refused as refused:
        logger.info("%s/%s is not copied: %s", org, ns, refused.reason)
    except Exception:
        logger.warning("copying %s/%s into its store failed", org, ns, exc_info=True)


@dataclass(frozen=True)
class _Conditions:
    """What the copy depends on, read with the index claimed: where it copies from, and the
    registry row and erasure that say whether it may."""

    marker: int
    claimable: bool


async def _conditions(cfg: Any, repo: Any) -> _Conditions:
    """With the index claimed: the marker, and whether the index is active, with rows of its
    own, not pinned, restricted or being erased, the same repository's and branch's, and its
    repository still has a shared branch (the registry, read again now)."""
    org, ns = cfg.org, cfg.namespace
    live = await reg.live_row(cfg, repo._ch) or {}
    await reg.refresh_db_repos(force=True, strict=True)
    return _Conditions(
        int(await repo.get_state(org, ns, MARKER_KEY) or 0),
        repos.shares_store(org, cfg.repo)
        and not (
            live.get("content_store")
            or _shares(cfg)
            or live.get("pinned")
            or live.get("classification") == "restricted"
            or reg.names_another(cfg, live)
            or await erasing.being_erased(org, ns)
        ),
    )


def _refusal(found: _Conditions) -> str:
    return "" if found.claimable else "pinned, restricted, shared, alone, replaced or being erased"


async def _copy(
    cfg: Any,
    repo: Any,
    lease: Any,
    budget: PassBudget,
    tables: list[str],
    twins: list[str],
    marker: int,
) -> None:
    org, ns = cfg.org, cfg.namespace
    store = content_stores.store_namespace(org, cfg.repo)
    size = _FILES
    while batch := await _next_batch(repo, org, ns, tables, marker, size):
        if not await lease.renew():
            return  # refused: the next pass claims the index again
        paths, done, chunks, started = [p for p, _v in batch], 0, 0, time.monotonic()
        try:
            with fenced(lease):
                for i in range(0, len(paths), _GROUP):
                    chunks += await _page(repo, org, ns, store, tables, paths[i : i + _GROUP])
                    done = min(i + _GROUP, len(paths))
                for label in twins:  # before the marker moves: it is never ahead of them
                    await fill_twin(repo._ch, org, store, label)
                marker = max(v for _p, v in batch)
                await repo.set_state(org, ns, MARKER_KEY, str(marker))
            logger.info(
                "%s/%s: copied %d files, %d chunks in %.1f s",
                org,
                ns,
                len(paths),
                chunks,
                time.monotonic() - started,
            )
        except EntryLockLost:  # out of time: the marker stays and the batch is made smaller
            if not done:
                logger.warning("%s/%s: %d files take longer than a batch has", org, ns, _GROUP)
                return
            size = max(1, int(done * 0.8))
        if budget.exhausted():
            return  # the next pass goes on from the marker


async def _next_batch(
    repo: Any, org: str, ns: str, tables: list[str], marker: int, size: int
) -> list[tuple[str, int]]:
    """The `size` files, at least, whose newest chunk row is newer than `marker`, the oldest
    first, with every file of the last version taken. A table that its limit cut has rows
    past its last version: no row newer than the earliest such last version counts, so that
    the marker, the newest version taken, never passes a row of that table that was not read.
    A file is copied whole, whatever table its version comes from."""
    pages: list[list[dict[str, Any]]] = []
    bound: int | None = None
    for table in tables:
        rows = await repo._ch.query_all(
            f"SELECT path, max(version) AS v FROM {table} WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND embedding_model NOT IN {twins:Array(String)}"
            " GROUP BY path HAVING v > {marker:UInt64} ORDER BY v LIMIT {size:UInt32} WITH TIES",
            {
                "org": org,
                "ns": ns,
                "marker": marker,
                "size": size,
                "twins": content_store.twin_labels(),
            },
        )
        pages.append(rows)
        if len(rows) >= size:  # cut by its limit
            last = int(rows[-1]["v"])
            bound = last if bound is None else min(bound, last)
    newest: dict[str, int] = {}
    for rows in pages:
        for r in rows:
            if bound is None or int(r["v"]) <= bound:
                newest[str(r["path"])] = max(newest.get(str(r["path"]), 0), int(r["v"]))
    ordered = sorted(newest.items(), key=lambda pv: (pv[1], pv[0]))
    if len(ordered) > size:
        last = ordered[size - 1][1]
        ordered = [pv for pv in ordered if pv[1] <= last]
    return ordered


def _store_ids(
    store: str, ns: str, rows: list[dict[str, Any]]
) -> dict[tuple[str, str, str], str | None]:
    """The id in the store of each of `rows`, by (model, path, own id). The row's own id was
    made from its namespace, path, scope, content hash and an ordinal that is no column: the
    ordinal that gives it is searched for, and the store's id is made the same way from the
    store's name and the head the row was embedded with (`content_stores.row_head`), as the
    ingest of a shared branch makes it from the file; None when none does. A row embedded
    with an older signature than the file's now gets an id of its own.
    The ordinal is looked for from 0 up to `_ORDINALS`: the rows of a file may have a gap in
    them (a repeat that is gone), so it is not bounded by their number."""
    out: dict[tuple[str, str, str], str | None] = {}
    for r in rows:
        key = (r["path"], r["scope"], str(r["content_hash"]))
        head = content_stores.row_head(r)
        out[(str(r["embedding_model"]), r["path"], str(r["chunk_id"]))] = next(
            (
                content_stores.chunk_id_in(store, *key, n, *head)
                for n in range(_ORDINALS)
                if content_stores.chunk_id_in(ns, *key, n) == str(r["chunk_id"])
            ),
            None,
        )
    return out


async def _page(
    repo: Any, org: str, ns: str, store: str, tables: list[str], paths: list[str]
) -> int:
    """One group of files: the member rows, one a chunk whatever the models its rows are
    embedded with, then the store rows of every model; the chunks copied."""
    ch = repo._ch
    wanted: dict[tuple[str, str], dict[str, Any]] = {}
    copies: dict[tuple[str, str], list[tuple[str, str]]] = {}
    unmatched = 0
    for table in tables:
        rows = await ch.query_all(
            "SELECT embedding_model, path, chunk_id, scope, toString(content_hash) AS content_hash,"
            " kind, start_line, end_line, doc_lines, symbol_ids,"
            " toString(indexed_commit) AS indexed_commit, embedding_dim, embed_last_error,"
            " context_text, context_description, context_source"
            f" FROM {table} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND path IN {paths:Array(String)}"
            " AND embedding_model NOT IN {twins:Array(String)} AND tombstoned_at IS NULL",
            {"org": org, "ns": ns, "paths": paths, "twins": content_store.twin_labels()},
        )
        ids = _store_ids(store, ns, rows)
        for r in rows:
            model, own = str(r["embedding_model"]), str(r["chunk_id"])
            if (sid := ids[(model, r["path"], own)]) is None:
                unmatched += 1
                continue
            wanted[(str(r["path"]), sid)] = r
            copies.setdefault((table, model), []).append((own, sid))
    if unmatched:
        logger.warning("%s/%s: %d chunk(s) have no id in the store", org, ns, unmatched)
    members = await ch.query_all(
        "SELECT * REPLACE (toString(indexed_commit) AS indexed_commit)"
        " FROM loom.code_chunk_members FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND path IN {paths:Array(String)}"
        " AND tombstoned_at IS NULL",
        {"org": org, "ns": ns, "paths": paths},
    )
    held = {(str(m["path"]), str(m["chunk_id"])): m for m in members}
    cols = content_store.MEMBER_COLUMNS
    write = [
        content_store._member_row(
            {
                **r,
                "org": org,
                "namespace": ns,
                "chunk_id": key[1],
                "tombstoned_at": None,
                "created_at": naive_utc_now(),
                "version": version_now(),
            }
        )
        for key, r in wanted.items()
        if key not in held or any(held[key][c] != r[c] for c in cols)
    ]
    gone = [repo.tombstone_of("code_chunk_members", m) for k, m in held.items() if k not in wanted]
    await repo.insert_rows("code_chunk_members", [*write, *gone])
    copied = 0
    for (table, model), items in copies.items():
        copied += await _copy_rows(repo, org, ns, store, table, model, paths, items)
    return copied


async def _copy_rows(
    repo: Any,
    org: str,
    ns: str,
    store: str,
    table: str,
    model: str,
    paths: list[str],
    items: list[tuple[str, str]],
) -> int:
    """The store rows of `items` (own id, store id) of `model`, copied inside ClickHouse and
    always written: a chunk without a vector, where the store holds it embedded, is written
    under a version that ranks it below the store's own row (`content_store.ranked_version`).
    Each row takes a clock of its own, as a row main writes does: the embedding recovery pages
    its scan by the clock, and passes no row of a clock it has read. The chunks written."""
    ch, version = repo._ch, version_now()
    for start in range(0, len(items), _COPY):
        part = items[start : start + _COPY]
        with _fenced():
            await ch.execute(
                f"INSERT INTO {table} SELECT * EXCEPT (clock)"
                " REPLACE ({store:String} AS namespace,"
                " toUUID(transform(toString(chunk_id), {src:Array(String)}, {dst:Array(String)},"
                " toString(chunk_id))) AS chunk_id,"
                " multiIf(embedding_dim > 0, bitOr(clock, {vectored:UInt64}),"
                " startsWith(embed_last_error, {unembedded:String}), clock,"
                " bitOr(clock, {wanted:UInt64})) AS version)"
                f" FROM (SELECT *, {{version:UInt64}} + rowNumberInAllBlocks() AS clock"
                f" FROM {table} FINAL WHERE org = {{org:String}}"
                " AND namespace = {ns:String} AND embedding_model = {model:String}"
                " AND path IN {paths:Array(String)} AND tombstoned_at IS NULL"
                " AND toString(chunk_id) IN {src:Array(String)})",
                {
                    "org": org,
                    "ns": ns,
                    "store": store,
                    "model": model,
                    "paths": paths,
                    "version": version,
                    "vectored": content_store.VECTORED,
                    "wanted": content_store.WANTED,
                    "unembedded": UNEMBEDDED_BY_DESIGN,
                    "src": [own for own, _sid in part],
                    "dst": [sid for _own, sid in part],
                },
            )
        version = max(version_now(), version + len(part))
    return len(items)
