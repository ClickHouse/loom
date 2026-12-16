"""The control contract of a repository's store: who is a member, which way it reads, and the
switches between.

Everything that decides or records where a member's chunks are read from goes through
`CodeStoreControl`: the registry of stores and members, the writers' pins on a store's paths,
the key revisions each process reports reading, and the toggles that move a member between
the store, rows of its own and a pin. A caller never branches on the storage authority: the
implementation is chosen once (`code_store_control`) and every method keeps the same promise
under either.

What each method guarantees is its docstring; what no implementation may break:

1. A registry row names a member's mapping in one piece. A reader that sees a switch sees the
   member's flag at least as new, and a process reports a key's revision only once it maps
   by it (`report_registry_reads`).
2. A cleanup that drops rows only the old mapping reads (a move's member rows, an unpin's own
   rows) runs only once every live process reports the switch (`fleet_reads_stores`, the
   toggles).
3. An ingest pass or a member write of a store member holds its entry for the whole write
   (`pass_holds`, `member_write`), and a toggle holds it from before its copy until the fleet
   has read the switch: no write is lost to a copy or a drop.
4. A store is created, joined, released or forgotten under the store's lock (`store_lock`): the
   last member's forget purges the store's content and retires it atomically with respect to
   a join, a revival and a backfill.
5. Bulk content (chunks, vectors, symbols, edges, member rows, term statistics) is ClickHouse's
   under every implementation. Where a method changes both, the control row commits first and
   a delete of content is recounted before the control row is finished.

Rows cross the contract as dicts in the columns of a registry row (`rows.REGISTRY_COLUMNS`,
plus `version`, the revision of the store's key, `updated_at` and what a change in flight
leaves on a member: `toggle` and `joining`), so the selectors in `rows` serve every
implementation.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Protocol

PINNED, UNPINNED, SWITCHING = "pinned", "unpinned", "unpinning"
"""What a toggle answers: done, or the switch is written and a process has not read it."""

StoreRow = dict[str, Any]
"""A registry row: `row_kind` is `repository` or `member`."""


class CodeStoreControl(Protocol):
    """The control plane of multi-branch repositories: a key per repository's store, the fleet's
    reads of it and the writers' pins."""

    # -- The registry and the fleet's acknowledgement -----------------------------------

    async def read_rows(self) -> list[StoreRow]:
        """Every row of the registry, inactive ones included, read now: no row older than a
        write that has returned."""
        ...

    def reading(self) -> AbstractAsyncContextManager[None]:
        """Registry reads run one at a time within a process: a read begun before a switch
        never installs its snapshot after one begun later. Re-entrant for the holder."""
        ...

    async def read_stores(self) -> bool:
        """Install the registry in the process's snapshot (`stores`), false when the read
        failed and the last snapshot was kept."""
        ...

    async def report_registry_reads(self, reads: Mapping[str, int]) -> None:
        """This process maps members by these key revisions (store key -> `rev`): the
        fleet's acknowledgement of every switch of those keys at or below them. Repeating the
        last report is a no-op; a failed report is retried by the next read."""
        ...

    async def fleet_reads_stores(self) -> bool:
        """Every live process in every deployment sharing the store runs a build that reads
        stores (the rolling-upgrade gate)."""
        ...

    async def require_fleet_reads_stores(self) -> None:
        """OVERLOADED (retry) unless `fleet_reads_stores`."""
        ...

    # -- Writers: entries, the store's lock, pins ---------------------------------------

    def pass_holds(self, *, inherit: bool = False) -> AbstractAsyncContextManager[Any]:
        """The entries an ingest pass holds as it takes them, all released at the end."""
        ...

    def member_write(self, org: str, namespace: str) -> AbstractAsyncContextManager[None]:
        """A write of a member's rows outside a pass holds its entry; `EntryLockHeld` when a
        pass or a toggle keeps it."""
        ...

    async def release_erased(self, busy: Collection[tuple[str, str]] = ()) -> list[str]:
        """Let go of the held entries whose erasure has begun, except `busy`."""
        ...

    def departed(self, org: str, namespace: str) -> bool:
        """The pass let go of the entry: no more work on it starts."""
        ...

    def is_member(self, org: str, namespace: str) -> bool:
        """The entry belongs to a store (no I/O)."""
        ...

    def store_lock(
        self, org: str, store: str, *, wait_s: float | None = None
    ) -> AbstractAsyncContextManager[Any]:
        """One writer of the store's content or membership at a time; OVERLOADED-shaped
        `LeaseBusy` when it stays held past `wait_s` (the deployment's wait by default)."""
        ...

    async def try_store_lock(self, org: str, store: str) -> Any | None:
        """The store's lock, renewed until `release_store_lock`, or None while another holder
        has it (the sweep skips a busy store instead of waiting)."""
        ...

    async def release_store_lock(self, lock: Any) -> None:
        """Let go of a lock `try_store_lock` returned, even when the caller is cancelled."""
        ...

    async def pin_paths(self, org: str, store: str, paths: list[str]) -> None:
        """A writer is about to adopt or write these paths in the store: a store row on them
        is live for the grace, whatever a sweep finds."""
        ...

    # -- Membership: creation, join, release, forget -------------------------------------

    async def create_store(
        self, *, shares: Callable[[], Awaitable[bool]] | None = None, **repository: Any
    ) -> str:
        """The store of a repository, with its first member; a tombstoned store of the same
        repository is revived under its name and seed. Returns the store's name."""
        ...

    async def convert_to_store(self, org: str, src: Any, *, join_policy: str = "") -> str:
        """Give an index that holds no store its repository's store, `src` its pinned first
        member and its serving siblings pinned members."""
        ...

    async def backfill_members(self, org: str, src: Any, store: str) -> list[str]:
        """Bring the repository's serving indexes no store holds into `store`, pinned."""
        ...

    async def join_member(
        self,
        org: str,
        source: str,
        namespace: str,
        *,
        org_readable: bool,
        pinned: bool = False,
        admits: Callable[[str, Any], Awaitable[bool]],
    ) -> str | None:
        """Write `namespace`'s member row beside `source`'s repository; the store it shares
        or '' for content of its own, None when `source` is a member of no store."""
        ...

    async def leave_member(self, org: str, namespace: str) -> None:
        """Take a member row back (a registration that failed)."""
        ...

    async def undo_creation(
        self, org: str, name: str, namespace: str, prior: StoreRow | None = None
    ) -> None:
        """Take a created or revived store and its first member back."""
        ...

    async def release_member(self, org: str, namespace: str, *, leaving: Iterable[str] = ()) -> int:
        """The erasure's release of one member after its purge: its bindings leave, every
        store row nobody names is reclaimed and the statistics recounted; the whole store goes
        with the last member. Idempotent. Returns the store rows reclaimed."""
        ...

    async def succeed_trunk(self, org: str, namespace: str) -> int:
        """Hand the trunk role of an erased member to the internal member naming the most
        store chunks. Returns 1 when the role moved."""
        ...

    async def forget_member(self, org: str, namespace: str) -> int:
        """The erasure's last step: the member's row inactive, and the repository's when no
        member is left (its content purged first). Returns rows written."""
        ...

    async def forget_org(self, org: str) -> int:
        """Delete every store control key of `org` (an org deletion, after its members are
        gone); the number deleted."""
        ...

    async def withdraw_member(self, org: str, namespace: str) -> int:
        """A pinned member that cannot share leaves the store but keeps its own rows."""
        ...

    async def reap_memberless(
        self, rows: list[StoreRow], *, now: datetime | None = None
    ) -> list[tuple[str, str]]:
        """Take back every repository row no member names, with its content and state."""
        ...

    # -- Toggles -------------------------------------------------------------------------

    async def pin(self, org: str, namespace: str) -> str:
        """Pin a member: its own rows, read plain. `pinned`, or `unpinning` while a process
        has not read the switch."""
        ...

    async def unpin(self, org: str, namespace: str) -> str:
        """Unpin a member: its reads go through the store and its own rows are dropped once
        the fleet has read the switch. `unpinned`, or `unpinning`."""
        ...

    async def unpin_pending(self, org: str, namespace: str) -> bool:
        """An unpin has switched and not finished."""
        ...

    async def resume_unpins(self) -> list[tuple[str, str]]:
        """Finish the unpins the fleet has read; the ones still waiting."""
        ...

    async def move_out(self, org: str, namespace: str, *, store: str = "") -> str:
        """One step of moving a member out of its store to content of its own: the phase it
        is left in, '' when done."""
        ...

    async def pending_moves(self) -> list[tuple[str, str]]:
        """Every (org, namespace) with a move under way."""
        ...

    async def join_candidates(
        self, rows: list[StoreRow], org: str, store: str, *, admits: bool
    ) -> list[str]:
        """The members the sweep may turn into store readers: the ones it began, and while
        the store admits and the fleet reads stores, the ones with content of their own."""
        ...

    async def advance_join(self, org: str, namespace: str) -> str:
        """Step a member as far as one sweep takes it toward reading its store."""
        ...


__all__ = ["PINNED", "SWITCHING", "UNPINNED", "CodeStoreControl", "StoreRow"]
