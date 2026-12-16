"""`KeeperStoreControl`: `CodeStoreControl` over the keys of each repository's store in
loom.control_state (`code_store/`), with the fleet's reads in its `code_store_reads/` keys.

Each method is the one entry of a module in this package; the modules hold the compare-and-set
sequences and nothing outside the package reaches into them. The repository a method works
through is the one handed to the constructor (a `CodeRepo`, or a stand-in in a test).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any

from server.code.app.index.store_control.contract import StoreRow
from server.code.app.index.store_control.keeper import (
    fence,
    fleet,
    join,
    lifecycle,
    membership,
    move,
    pin,
    snapshot,
)
from server.code.app.index.store_control.keeper.registry import (
    LEASE_TTL_S,
    registry_rows,
    store_lease_name,
)
from server.core import leases
from server.settings import settings


class KeeperStoreControl:
    """The Keeper implementation of `CodeStoreControl`."""

    def __init__(self, repo: Any | None = None, *, ch: Any | None = None) -> None:
        self._repo_arg = repo
        self._ch_arg = ch

    @property
    def repo(self) -> Any:
        if self._repo_arg is None:
            from server.code.store.index import CodeRepo

            self._repo_arg = CodeRepo(self._ch_arg)
        return self._repo_arg

    # -- The registry and the fleet's acknowledgement

    async def read_rows(self) -> list[StoreRow]:
        return await registry_rows(self.repo)

    def reading(self) -> AbstractAsyncContextManager[None]:
        return snapshot.one_read_at_a_time()

    async def read_stores(self) -> bool:
        return await snapshot.read_stores(self._ch_arg)

    async def report_registry_reads(self, reads: Mapping[str, int]) -> None:
        await snapshot.report_registry_reads(self._ch_arg, reads)

    async def fleet_reads_stores(self) -> bool:
        return await fleet.fleet_reads_stores(self.repo._ch)

    async def require_fleet_reads_stores(self) -> None:
        await fleet.require_fleet_reads_stores(self.repo._ch)

    # -- Writers

    def pass_holds(self, *, inherit: bool = False) -> AbstractAsyncContextManager[Any]:
        return fence.pass_holds(inherit=inherit)

    def member_write(self, org: str, namespace: str) -> AbstractAsyncContextManager[None]:
        return fence.member_write(org, namespace)

    async def release_erased(self, busy: Collection[tuple[str, str]] = ()) -> list[str]:
        return await fence.release_erased(busy)

    def departed(self, org: str, namespace: str) -> bool:
        return fence.departed(org, namespace)

    def is_member(self, org: str, namespace: str) -> bool:
        return fence.is_member(org, namespace)

    def store_lock(
        self, org: str, store: str, *, wait_s: float | None = None
    ) -> AbstractAsyncContextManager[Any]:
        return leases.cluster_lease(
            store_lease_name(org, store),
            ttl_s=LEASE_TTL_S,
            wait_s=settings.code_store_lease_wait_seconds if wait_s is None else wait_s,
        )

    async def try_store_lock(self, org: str, store: str) -> Any | None:
        return await leases.take(store_lease_name(org, store), ttl_s=LEASE_TTL_S, renew=True)

    async def release_store_lock(self, lock: Any) -> None:
        await leases.release_shielded(lock)

    async def pin_paths(self, org: str, store: str, paths: list[str]) -> None:
        await self.repo.pin_store_paths(org, store, paths)

    # -- Membership

    async def create_store(
        self, *, shares: Callable[[], Awaitable[bool]] | None = None, **repository: Any
    ) -> str:
        return await lifecycle.create_store(shares=shares, **repository)

    async def convert_to_store(self, org: str, src: Any, *, join_policy: str = "") -> str:
        return await lifecycle.convert_to_store(org, src, join_policy=join_policy)

    async def backfill_members(self, org: str, src: Any, store: str) -> list[str]:
        return await lifecycle.backfill_members(org, src, store)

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
        return await lifecycle.join_store(
            org, source, namespace, org_readable=org_readable, pinned=pinned, admits=admits
        )

    async def leave_member(self, org: str, namespace: str) -> None:
        await lifecycle.leave_store(org, namespace)

    async def undo_creation(
        self, org: str, name: str, namespace: str, prior: StoreRow | None = None
    ) -> None:
        await lifecycle.drop_store(org, name, namespace, prior)

    async def release_member(self, org: str, namespace: str, *, leaving: Iterable[str] = ()) -> int:
        return await membership.release_member(org, namespace, repo=self.repo, leaving=leaving)

    async def succeed_trunk(self, org: str, namespace: str) -> int:
        return await membership.succeed_trunk(org, namespace, repo=self.repo)

    async def forget_member(self, org: str, namespace: str) -> int:
        return await membership.forget_member(org, namespace, repo=self.repo)

    async def forget_org(self, org: str) -> int:
        """Delete every store control key of `org` (org deletion, after its members are
        gone); the number deleted. Reached through the contract so no other module names
        the control table."""
        from server.code.store.index.store_control import STORE_KEY_PREFIX
        from server.core.control_state import control_state

        state = control_state(getattr(self.repo, "_ch", None))
        docs = await state.read_prefix(f"{STORE_KEY_PREFIX}{org}:")
        for doc in docs:
            await state.delete_if(doc.key, doc.rev, doc.gen)
        return len(docs)

    async def withdraw_member(self, org: str, namespace: str) -> int:
        return await membership.withdraw_member(org, namespace, repo=self.repo)

    async def reap_memberless(
        self, rows: list[StoreRow], *, now: datetime | None = None
    ) -> list[tuple[str, str]]:
        return await membership.reap_memberless(rows, repo=self.repo, now=now)

    # -- Toggles

    async def pin(self, org: str, namespace: str) -> str:
        return await pin.pin(org, namespace, repo=self.repo)

    async def unpin(self, org: str, namespace: str) -> str:
        return await pin.unpin(org, namespace, repo=self.repo)

    async def unpin_pending(self, org: str, namespace: str) -> bool:
        return await pin.unpin_pending(org, namespace, self.repo)

    async def resume_unpins(self) -> list[tuple[str, str]]:
        return await pin.resume_pending(self.repo)

    async def move_out(self, org: str, namespace: str, *, store: str = "") -> str:
        return await move.move_out(org, namespace, repo=self.repo, store=store)

    async def pending_moves(self) -> list[tuple[str, str]]:
        return await move.pending(self.repo)

    async def join_candidates(
        self, rows: list[StoreRow], org: str, store: str, *, admits: bool
    ) -> list[str]:
        began = join.marked(rows, org, store)
        reads = admits and await self.fleet_reads_stores()
        owed = join.waiting(rows, org, store) if reads else []
        return sorted({*began, *owed})

    async def advance_join(self, org: str, namespace: str) -> str:
        return await join.advance(org, namespace, repo=self.repo)
