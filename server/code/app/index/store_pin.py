"""Giving a shared branch chunk rows of its own (`code.repo.pin`).

The branch's view of its repository's store (`content_store`) is written as rows of its own
in every chunk table, its prefix twins refilled from them, and then its registry row loses
`content_store`. One direction. A reader that has not heard of the change yet still reads
the store through the branch's member rows, which stay until the next freeing
(`store_sweep`) finds the branch no longer shares the store. The branch's passes are held
off by its entry lock for the copy and its worker pass by the claim the pin holds
(`grants`); the store's lease keeps the freeing from taking what the copy reads.
"""

from __future__ import annotations

import contextlib
import time
from datetime import UTC, datetime
from typing import Any

from server.auth.grant_claims import account_change
from server.code.app.index import grants
from server.code.app.index import repo_registry as reg
from server.code.app.index.entry_lock import (
    EntryLockHeld,
    copy_busy,
    copy_lease_name,
    entry_lock,
    pass_lease,
)
from server.code.store.index import CodeRepo, content_store
from server.code.store.index.prefix_twin import fill_twin, is_prefix_twin
from server.core import ch as ch_core
from server.core import governance_journal
from server.core.errors import ValidationError
from server.core.listed_names import quoted_name
from server.core.vectors.code_tables import mapping


class NotBuilt(Exception):
    """The branch has no first index."""


async def pin(cfg: Any, *, ch: Any | None = None) -> int:
    """Copy `cfg`'s view of its store into rows of its own, then clear `content_store` and set
    `pinned` in its registry row; the chunk rows copied. An index that has rows of its own
    already is only marked: nothing is copied. `NotBuilt`, or `EntryLockHeld` while a pass
    holds the branch or the store. The request's `cfg` is what its caller read before the locks: the
    registry row read under them decides (`_live_store`), and the copy is bound to its store."""
    ch = ch or ch_core.get_client()
    repo = CodeRepo(ch)
    org, ns = cfg.org, cfg.namespace
    if not await repo.get_state(org, ns, "git_head"):
        raise NotBuilt(ns)
    twins = [label for label in mapping() if is_prefix_twin(label)]
    copied = 0
    # The ingest pass of the entry holds `code_refresh` where a pass is leased: a pass that
    # wrote through the old rows would not find its writes in the branch's own. A ClickHouse
    # worker pass holds no such lease and serves a shared branch under its copy claim
    # (`ingest_pass._Claims`), which the pin takes, and reads the registry row under.
    async with contextlib.AsyncExitStack() as held:
        await held.enter_async_context(entry_lock(org, ns, wait=False))
        await held.enter_async_context(pass_lease("code_refresh", org, ns))
        try:
            grant = await held.enter_async_context(
                grants.granted(
                    org, ns, copy_lease_name(org, ns), lambda: _live_store(cfg, ch), renew=True
                )
            )
        except EntryLockHeld:
            raise copy_busy(ns) from None
        store = grant.values
        if not store:  # rows of its own: nothing to copy
            await _publish(cfg, ch, repo, store)
            return 0
        async with pass_lease("code_store", org, store):
            # A shared branch holds no chunk rows of its own: those it has are what an earlier
            # try cut short copied, and a commit may have deleted a chunk since. They go
            # before the copy.
            with governance_journal.not_journalled("code.reindex"):
                for table in content_store.chunk_tables():
                    await content_store.drop_chunk_rows(repo, org, ns, table)
            for table in content_store.own_tables():
                copied += await content_store.own_chunk_rows(repo, org, ns, table, store)
            await content_store.own_tombstones(repo, org, ns)
            for label in twins:  # widths of one model may share a physical table
                await fill_twin(ch, org, ns, label)
            await _publish(cfg, ch, repo, store)
    return copied


async def _publish(cfg: Any, ch: Any, repo: Any, store: str) -> None:
    """Clear `content_store` and set `pinned`. The row is read again where it is written, under
    the claim `code.repo.remove` holds: a removal since the first read is not written over. The
    version is above the row's, whatever the clock says, so the write is the one `FINAL` keeps."""
    ns = cfg.namespace
    async with account_change(cfg.org, ns):
        row = await _live_row(cfg, ch)
        if (row.get("content_store") or "") != store or row.get("pinned"):
            raise ValidationError(
                f"{quoted_name(ns)} changed while it was pinned; retry", code="BUSY"
            )
        now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
        await repo.insert_code_repo_row(
            {
                **row,
                "content_store": "",
                "pinned": 1,
                "updated_at": now,
                "version": max(time.time_ns(), int(row.get("version") or 0) + 1),
            }
        )
    await reg.refresh_db_repos(force=True)


async def _live_row(cfg: Any, ch: Any) -> dict[str, Any]:
    row = await reg.live_row(cfg, ch)
    if not isinstance(row, dict) or not row:
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} has no active registry row", code="NOT_A_REPO"
        )
    return row


async def _live_store(cfg: Any, ch: Any) -> str:
    """The store the registry row names now, read under the branch's locks: the one `cfg` was
    asked with, "" for an index with rows of its own. A request that carries an older view finds
    nothing to delete."""
    row = await _live_row(cfg, ch)
    if row.get("pinned"):
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} is pinned already", code="ALREADY_PINNED"
        )
    store = str(row.get("content_store") or "")
    if store != cfg.content_store:
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} changed since the request; retry", code="BUSY"
        )
    return store
