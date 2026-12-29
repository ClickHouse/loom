"""Giving a shared branch chunk rows of its own (`code.repo.pin`).

The branch's view of its repository's store (`content_store`) is written as rows of its own
in every chunk table, its prefix twins refilled from them, and then its registry row loses
`content_store`. One direction. A reader that has not heard of the change yet still reads
the store through the branch's member rows, which stay until the next freeing
(`store_sweep`) finds the branch no longer shares the store. The branch's passes are held
off by its entry lock for the copy and its ingest pass by the refresh lease the pin holds
(`grants`); the store's lease keeps the freeing from taking what the copy reads.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

from server.auth.context import current_caller
from server.auth.grant_claims import account_change
from server.code.app.index import grants, store_sweep
from server.code.app.index import repo_registry as reg
from server.code.app.index.entry_lock import check_held, entry_lock, pass_lease
from server.code.store.index import CodeRepo, content_store
from server.code.store.index.prefix_twin import fill_twin, is_prefix_twin
from server.core import ch as ch_core
from server.core import governance_journal
from server.core.ch import sequential_reads
from server.core.errors import ValidationError
from server.core.listed_names import quoted_name
from server.core.vectors.code_tables import mapping
from server.core.vectors.index import domain as index_domain
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES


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
    with sequential_reads():  # a first index that has just ended elsewhere is one
        await _require_built(repo, org, ns)
    twins = [label for label in mapping() if is_prefix_twin(label)]
    copied = 0
    # The entry's refresh lease, waited for as `code.refresh` waits: a pass that wrote through
    # the old rows would not find its writes in the branch's own, so no pass of the entry runs
    # from here to the publication, and the registry row is read under the lease.
    async with contextlib.AsyncExitStack() as held:
        await held.enter_async_context(entry_lock(org, ns, wait=False))
        grant = await held.enter_async_context(
            grants.refresh_claim(org, ns, lambda: _live_store(cfg, ch))
        )
        store = grant.values
        if not store:  # rows of its own: nothing to copy
            await _publish(cfg, ch, repo, store)
            return 0
        # What the copy reads was written by a pass whose lease this pin waited for, maybe
        # through another replica: one that lags would leave its chunks out of the copy.
        held.enter_context(sequential_reads())
        async with pass_lease("code_store", org, store):
            # A shared branch holds no chunk rows of its own: those it has are what an earlier
            # try cut short copied, and a commit may have deleted a chunk since. They go
            # before the copy, the lexical rows their insert made first, then the chunk rows
            # in every chunk table Loom names (`content_store.store_tables`), the ones the copy
            # writes: a table whose mapping was removed keeps the branch's rows for its return.
            # A claim or lease lost from here on stops the pin: nothing is deleted, written or
            # published after it.
            tables = await content_store.store_tables(ch)
            with governance_journal.not_journalled("code.repo.pin"):
                for table in [*store_sweep.LEXICAL_TABLES, *tables]:
                    await content_store.drop_chunk_rows(repo, org, ns, table)
            for table in tables:
                copied += await content_store.own_chunk_rows(repo, org, ns, table, store)
            await content_store.own_tombstones(repo, org, ns)
            for label in twins:  # widths of one model may share a physical table
                await fill_twin(ch, org, ns, label)
            # The copy went in past the hook that keeps a class graph whole
            # (`class_index.write_rows`): a graph of the branch's namespace lacks these rows, so
            # it is built again. A namespace with no graph is asked for none.
            await index_state.request_reset(
                CLASS_INDEXES["code"],
                org,
                [ns],
                index_domain.RESET_SET,
                actor=current_caller()[0] or "process:code-repo-pin",
                ch=ch,
            )
            await _publish(cfg, ch, repo, store)
    return copied


async def _require_built(repo: Any, org: str, ns: str) -> None:
    if not await repo.get_state(org, ns, "git_head"):
        raise NotBuilt(ns)


async def _publish(cfg: Any, ch: Any, repo: Any, store: str) -> None:
    """Clear `content_store` and set `pinned`. The row is read again where it is written, under
    the claim `code.repo.remove` holds: a removal since the first read is not written over. The
    version is above the row's, whatever the clock says, so the write is the one `FINAL` keeps.
    `updated_at` stays: the registrar orders access decisions by it, and a pin is none."""
    ns = cfg.namespace
    async with account_change(cfg.org, ns):
        row = await _live_row(cfg, ch)
        if (row.get("content_store") or "") != store or row.get("pinned"):
            raise ValidationError(
                f"{quoted_name(ns)} changed while it was pinned; retry", code="BUSY"
            )
        check_held()  # after the last read; the write checks it again before each attempt
        await repo.insert_code_repo_row(
            {
                **row,
                "content_store": "",
                "pinned": 1,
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
    if reg.names_another(cfg, row):
        raise ValidationError(reg.REPLACED.format(quoted_name(cfg.namespace)), code="BUSY")
    return row


async def _live_store(cfg: Any, ch: Any) -> str:
    """The store the registry row names now, read under the branch's claim, "" for an index with
    rows of its own: the claim covers what changed since the request, whose `cfg` decides
    nothing. `NotBuilt` when the entry it covers has no first index, which one added again under
    the namespace since the request has not."""
    row = await _live_row(cfg, ch)
    with sequential_reads():
        await _require_built(CodeRepo(ch), cfg.org, cfg.namespace)
    if row.get("pinned"):
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} is pinned already", code="ALREADY_PINNED"
        )
    return str(row.get("content_store") or "")
