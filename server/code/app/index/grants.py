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
- every writer of the state a grant reads takes the same name (`granted`, `copy_claim`,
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
from server.code.store.index import content_store
from server.core import leases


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
) -> AsyncIterator[Grant[V]]:
    """Take the lease `name` without waiting, read under it, refuse or grant (the module
    docstring). Renewed for the block; with `fence` its loss cancels the block and fences the
    code store's writes. `route`, with the values read, names the store the block's writes of
    `namespace` go by. Not a transaction."""
    lease = await entry_lock.take_claim(org, namespace, name)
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
async def copy_claim[V](
    org: str,
    namespace: str,
    read: Callable[[], Awaitable[V]] | None = None,
    refuse: Callable[[V], str] = _grants_all,
    **flags: Any,
) -> AsyncIterator[Grant[Any]]:
    """The claim on an index, the one a copy into its store, a pass over a shared branch, a pin,
    a removal and an access change hold: a grant on `entry_lock.copy_lease_name`, `BUSY` while
    another holds it, reading what the operation decides on under it (`read`, `refuse`)."""

    async def nothing() -> None:
        return None

    async with contextlib.AsyncExitStack() as held:
        try:
            grant = await held.enter_async_context(
                granted(
                    org,
                    namespace,
                    entry_lock.copy_lease_name(org, namespace),
                    read or nothing,  # type: ignore[arg-type]
                    refuse,
                    **flags,
                )
            )
        except entry_lock.EntryLockHeld:
            raise entry_lock.copy_busy(namespace) from None
        yield grant


async def route_read(org: str, namespace: str) -> str:
    """The store `namespace` reads and writes its chunk rows by, read strictly, now."""
    from server.code.app.index.repo_registry import refresh_db_repos
    from server.code.domain.index.repos import content_store_of

    await refresh_db_repos(force=True, strict=True)
    return content_store_of(org, namespace)


@contextlib.asynccontextmanager
async def branch_claim(org: str, namespace: str) -> AsyncIterator[Grant[str] | None]:
    """The claim a writer of a branch's chunk rows holds for its run: for a branch that shares
    its repository's store (by the snapshot, a hint), the copy claim, `BUSY` while another
    holds it, with the route read under it; for a branch with rows of its own, none (None),
    as upstream's writers have none. A pass, `loom code backfill`, the re-embed and the other
    command-line writers of the inventory take it."""
    from server.code.domain.index.repos import content_store_of

    if not content_store_of(org, namespace):
        yield None
        return
    async with copy_claim(
        org, namespace, lambda: route_read(org, namespace), route=lambda store: store
    ) as grant:
        yield grant
