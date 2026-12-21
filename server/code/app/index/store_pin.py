"""Giving a shared branch chunk rows of its own (`code.repo.pin`).

The branch's view of its repository's store (`content_store`) is written as rows of its own
in every chunk table, its prefix twins refilled from them, and then its registry row loses
`content_store`. One direction. A reader that has not heard of the change yet still reads
the store through the branch's member rows, which stay until the next freeing
(`store_sweep`) finds the branch no longer shares the store. The branch's passes are held
off by its entry lock for the copy; the store's lease keeps the freeing from taking what the
copy reads.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from server.auth.grant_claims import account_change
from server.code.app.index import repo_registry as reg
from server.code.app.index.entry_lock import entry_lock, pass_lease
from server.code.store.index import CodeRepo, content_store
from server.code.store.index.prefix_twin import fill_twin, is_prefix_twin
from server.core import ch as ch_core
from server.core import governance_journal
from server.core.errors import ValidationError
from server.core.vectors.code_tables import code_vector_table, mapping


class NotBuilt(Exception):
    """The branch has no first index."""


async def pin(cfg: Any, *, ch: Any | None = None) -> int:
    """Copy `cfg`'s view of its store into rows of its own, then clear `content_store` in its
    registry row; the chunk rows copied. `NotBuilt`, or `EntryLockHeld` while a pass holds the
    branch or the store. The request's `cfg` is what its caller read before the locks: the
    registry row read under them decides (`_live_store`), and the copy is bound to its store."""
    ch = ch or ch_core.get_client()
    repo = CodeRepo(ch)
    org, ns = cfg.org, cfg.namespace
    if not await repo.get_state(org, ns, "git_head"):
        raise NotBuilt(ns)
    twins = [label for label in mapping() if is_prefix_twin(label)]
    twin_tables = {code_vector_table(label) for label in twins}
    copied = 0
    # The ingest pass of the entry holds `code_refresh` where a pass is leased: a pass that
    # wrote through the old rows would not find its writes in the branch's own.
    async with entry_lock(org, ns, wait=False), pass_lease("code_refresh", org, ns):
        store = await _live_store(cfg, ch)
        async with pass_lease("code_store", org, store):
            # A shared branch holds no chunk rows of its own: those it has are what an earlier
            # try cut short copied, and a commit may have deleted a chunk since. They go
            # before the copy.
            with governance_journal.not_journalled("code.reindex"):
                for table in content_store.chunk_tables():
                    await content_store.drop_chunk_rows(repo, org, ns, table)
            for table in content_store.chunk_tables():
                if table not in twin_tables:
                    copied += await content_store.own_chunk_rows(repo, org, ns, table, store)
            for label in twins:  # widths of one model may share a physical table
                await fill_twin(ch, org, ns, label)
            # The row is read again where it is written, under the claim `code.repo.remove`
            # holds: a removal since the first read is not written over.
            async with account_change(org, ns):
                row = await _live_row(cfg, ch)
                if row.get("content_store") != store:
                    raise ValidationError(f"{ns} changed while it was pinned; retry", code="BUSY")
                now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
                await repo.insert_code_repo_row(
                    {**row, "content_store": "", "updated_at": now, "version": time.time_ns()}
                )
    await reg.refresh_db_repos(force=True)
    return copied


async def _live_row(cfg: Any, ch: Any) -> dict[str, Any]:
    row = await reg.live_row(cfg, ch)
    if not isinstance(row, dict) or not row:
        raise ValidationError(f"{cfg.namespace} has no active registry row", code="NOT_A_REPO")
    return row


async def _live_store(cfg: Any, ch: Any) -> str:
    """The store the registry row names now, read under the branch's locks: the one `cfg` was
    asked with, and not empty. A request that carries an older view finds nothing to delete."""
    store = str((await _live_row(cfg, ch)).get("content_store") or "")
    if not store:
        raise ValidationError(
            f"{cfg.namespace} has chunk rows of its own already", code="ALREADY_PINNED"
        )
    if store != cfg.content_store:
        raise ValidationError(f"{cfg.namespace} changed since the request; retry", code="BUSY")
    return store
