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
- every writer of the state a grant reads takes the same name (`grants.granted` or
  `entry_lock.copy_claim`), or the read under the claim proves nothing.

`renew` keeps the lease renewed for the block (a claim held across a pass), `fence` also
fences the code store's writes by it (`entry_lock.holding`). Neither is a transaction:
there is no rollback, what the block has written stays, and crash safety stays with the
order of the writes and the marker.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from server.code.app.index import entry_lock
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
    renew: bool = False,
    fence: bool = False,
) -> AsyncIterator[Grant[V]]:
    """Take the lease `name` without waiting, read under it, refuse or grant (the module
    docstring). Not a transaction."""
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
        yield Grant(lease, values)
