"""A claim that grants or refuses, and the values its decisions use.

An operation that depends on conditions (a registry row, an erasure, a marker) must read them
under the claim that protects what it writes, and use nothing it read before. `granted` is
that shape in one place: it takes the lease `name` without waiting, reads the conditions
under it, lets the caller refuse on what was read, and hands out the lease with the values:

    async with granted(org, ns, name, read=read, refuse=refuse) as grant:
        decide_with(grant.values)

- the lease is held (`EntryLockHeld` at once when another holds it, `EntryLockUnavailable`
  when it could not be asked); the caller maps both: BUSY, or the next pass;
- `read()` runs under it and returns the values; a failing read releases the lease and
  raises;
- `refuse(values)` returns a reason, or "" to grant; a reason releases the lease and raises
  `Refused`, which the caller maps;
- a cheap test before the claim ("nothing owed, skip") may stay as a hint, never as an input:
  the work uses `grant.values` alone;
- every writer of the state a grant reads takes the same name (`granted`, `refresh_claim`,
  `branch_claim`), or the read under the claim proves nothing;
- a grant is renewed, and its loss stops the work: by default (`fence`) the block is cancelled
  and the code store's writes are fenced by it, together with every other lease the operation
  holds (`entry_lock.holding`); a caller that fences by the lease itself (`fence=False`, a pass
  holding one grant per entry) asks for `entry_lock.fencing` and checks `lease.held`;
- `route` hands the block the route the grant read (the store a shared branch's rows are read
  from and written to, "" for rows of its own): the writes of the block take it from there
  (`content_store.routed`), never from the registry snapshot.

Not a transaction: there is no rollback, what the block has written stays, and crash safety
stays with the order of the writes and the marker.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from server.code.app.index import entry_lock
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import content_store
from server.core import leases
from server.core.listed_names import quoted_name


class Refused(Exception):
    """`refuse` named a reason: the lease is released and nothing was granted."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Grant[V]:
    """The lease held and the values read under it."""

    lease: leases.Lease
    values: V


def _grants_all(_values: object) -> str:
    return ""


@contextlib.asynccontextmanager
async def granted[V](
    org: str,
    namespace: str,
    name: str,
    read: Callable[[], Awaitable[V]],
    refuse: Callable[[V], str] = _grants_all,
    *,
    fence: bool = True,
    renew: bool = True,
    route: Callable[[V], str] | None = None,
    wait_s: float = 0.0,
) -> AsyncIterator[Grant[V]]:
    """Take the lease `name` without waiting, read under it, refuse or grant (the module
    docstring). Renewed for the block; with `fence` its loss cancels the block and fences the
    code store's writes. `route`, with the values read, names the store the block's writes of
    `namespace` go by. Not a transaction."""
    lease = await entry_lock.take_claim(org, namespace, name, wait_s=wait_s)
    async with contextlib.AsyncExitStack() as held:
        if fence:
            await held.enter_async_context(entry_lock.holding(lease))
        else:
            held.push_async_callback(leases.release_shielded, lease)
            if renew:
                lease.keep_renewed()
        values = await read()
        if reason := refuse(values):
            raise Refused(reason)
        if route is not None:
            held.enter_context(content_store.routed(org, namespace, route(values)))
        yield Grant(lease, values)


@contextlib.asynccontextmanager
async def _claim[V](
    org: str,
    namespace: str,
    name: str,
    read: Callable[[], Awaitable[V]] | None,
    refuse: Callable[[V], str],
    wait_s: float,
    busy: Callable[[str, str], Exception],
    **flags: Any,
) -> AsyncIterator[Grant[Any]]:
    async def nothing() -> None:
        return None

    async with contextlib.AsyncExitStack() as held:
        try:
            grant = await held.enter_async_context(
                granted(
                    org,
                    namespace,
                    name,
                    read or nothing,
                    refuse,
                    wait_s=wait_s,
                    **flags,
                )
            )
        except entry_lock.EntryLockHeld as held_by:
            raise busy(namespace, held_by.holder) from None
        except entry_lock.EntryLockUnavailable:
            raise _busy(
                f"the lease of {quoted_name(namespace)} could not be asked for; retry shortly"
            ) from None
        yield grant


def copy_claim[V](
    org: str,
    namespace: str,
    read: Callable[[], Awaitable[V]] | None = None,
    refuse: Callable[[V], str] = _grants_all,
    **flags: Any,
) -> contextlib.AbstractAsyncContextManager[Grant[Any]]:
    """The claim on an index while it is copied into its repository's store, `BUSY` while
    another holds it: the copy's own batches and its marker (`store_fill`)."""
    return _claim(
        org,
        namespace,
        entry_lock.copy_lease_name(org, namespace),
        read,
        refuse,
        0.0,
        entry_lock.copy_busy,
        **flags,
    )


def refresh_claim[V](
    org: str,
    namespace: str,
    read: Callable[[], Awaitable[V]] | None = None,
    refuse: Callable[[V], str] = _grants_all,
    **flags: Any,
) -> contextlib.AbstractAsyncContextManager[Grant[Any]]:
    """The entry's refresh lease (`code_refresh`, the one `code.refresh` and the ingest pass
    hold while they index the entry), as a grant: the lock of whatever writes the branch. It is
    waited for as long as a pass may hold it, and within a request no longer than the request
    leaves its writes (`refresh_wait_s`). `BUSY` when it stays held, with nothing changed, naming
    the holder (`holder`) the last attempt read."""
    from server.code.app.ingest import refresh_lease_name

    return _claim(
        org,
        namespace,
        refresh_lease_name(org, namespace),
        read,
        refuse,
        refresh_wait_s(),
        entry_lock.refresh_busy,
        **flags,
    )


def store_claim(org: str, store: str) -> contextlib.AbstractAsyncContextManager[Grant[Any]]:
    """The lease of a repository's store, which a pin and a freeing hold: for a writer of its
    rows that is not a branch's own write. Waited for as `refresh_claim` is, `BUSY` after."""
    return _claim(
        org,
        store,
        entry_lock.pass_lease_name("code_store", org, store),
        None,
        _grants_all,
        refresh_wait_s(),
        entry_lock.refresh_busy,
    )


def refresh_wait_s() -> float:
    """How long a claim waits for the refresh lease: as long as an ingest pass may hold it, and
    in a request at most until `HANDOFF_BEFORE_DEADLINE_S` before its write deadline, the
    share the removal keeps for its writes; none once that is past. Each wait of a request
    draws on the same deadline, so `code.repo.remove_all`'s branches share it."""
    from server.core import write_deadline
    from server.workers.registry import pass_deadline_seconds

    wait_s = pass_deadline_seconds("code_ingest")
    left = write_deadline.left_s()
    if left is None:
        return wait_s
    return max(0.0, min(wait_s, left - write_deadline.HANDOFF_BEFORE_DEADLINE_S))


async def refresh_holder(org: str, namespace: str) -> leases.HolderRow | None:
    """Who holds the entry's refresh lease now, with a renewal that has not lapsed; None when
    nobody does. A store write of the branch (a pin, a removal, an access change, a copy, a
    refresh) waits for this holder, or is refused `BUSY` naming it."""
    from server.code.app.ingest import refresh_lease_name

    row = await leases.holder_row(refresh_lease_name(org, namespace))
    return None if row is None or row.stale else row


def _not_a_repo(namespace: str) -> Exception:
    from server.core.errors import ValidationError

    return ValidationError(f"{quoted_name(namespace)} was removed", code="NOT_A_REPO")


def _busy(message: str) -> Exception:
    from server.core.errors import ValidationError

    return ValidationError(message, code="BUSY")


async def route_read(org: str, namespace: str, chosen: RepoConfig | None = None) -> str:
    """The store `namespace` reads and writes its chunk rows by, read strictly, now; "" for
    rows of its own (a pinned branch). `NOT_A_REPO` for an entry removed meanwhile, which has no
    route: its rows are erased, and a write would bring some back. `BUSY` when the namespace is
    now another repository's, remote's or branch's than `chosen`, the entry the caller selected
    before the claim: its files are not written into the other's index."""
    from server.code.app.index.repo_registry import REPLACED, refresh_db_repos, replaced
    from server.code.domain.index.repos import content_store_of, still_listed

    await refresh_db_repos(force=True, strict=True)
    if not still_listed(org, namespace):
        raise _not_a_repo(namespace)
    if chosen is not None and replaced(chosen):
        raise _busy(REPLACED.format(quoted_name(namespace)))
    return content_store_of(org, namespace)


async def route_decided(org: str, namespace: str) -> bool:
    """Whether `namespace` has a route to write by: a configuration entry the registry's last
    read left undecided is decided now (`repo_registry.settle_operator_routes`)."""
    from server.code.app.index.repo_registry import settle_operator_routes
    from server.code.domain.index.repos import route_undecided

    if route_undecided(org, namespace):
        await settle_operator_routes()
    return not route_undecided(org, namespace)


async def grant_route(org: str, namespace: str) -> str | None:
    """For a grant that could reach beyond the org rule: the store `namespace` reads its chunk
    content from, by its registry row read now, else its configuration entry's route; None
    while that route is not decided (`route_decided`)."""
    from server.code.domain.index.repos import operator_store_of
    from server.code.store.index import CodeRepo

    if not await route_decided(org, namespace):
        return None
    return await CodeRepo().content_store_of(org, namespace) or operator_store_of(org, namespace)


@contextlib.asynccontextmanager
async def branch_claim(
    org: str, namespace: str, chosen: RepoConfig | None = None
) -> AsyncIterator[Grant[str] | None]:
    """The claim a writer of a branch's chunk rows holds for its run: for a branch that shares
    its repository's store (by the snapshot, a hint), the refresh lease (`refresh_claim`) with
    the route read under it; for a branch with rows of its own, none (None), as upstream's
    writers have none. A pass, `loom code backfill`, the re-embed and the other
    command-line writers of the inventory take it. `NOT_A_REPO` for a removed entry: it names no
    store either, and has no rows of its own to write. `BUSY` while the route of a configuration
    entry is not decided, and when the namespace was given to another repository or branch than
    the entry the command selected: `chosen`, or the one listed when the claim is asked for."""
    from server.code.domain.index.repos import content_store_of, removed, repo_for_namespace

    if removed(org, namespace):
        raise _not_a_repo(namespace)
    if not await route_decided(org, namespace):
        raise _busy(
            f"where {quoted_name(namespace)} keeps its chunk rows is not decided yet; retry shortly"
        )
    if not content_store_of(org, namespace):
        yield None
        return
    selected = chosen or repo_for_namespace(org, namespace)
    async with refresh_claim(
        org, namespace, lambda: route_read(org, namespace, selected), route=lambda store: store
    ) as grant:
        yield grant
