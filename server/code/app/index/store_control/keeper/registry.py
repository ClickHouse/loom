"""The registry of stores as Keeper keeps it: reading every key, and the one way a key
changes.

A change of a store's control state is `mutate`: read the key (its `rev` and `body`),
decide the new body from what was read, write it with one strict compare-and-set on that
`rev`, and when the key had moved on read again and decide again. Nothing else writes a key,
so no lease, version row or barrier stands between two writers: of two that read one value
one lands, and the other decides again from the value the first left.

`decide` runs between the read and the write and may wait on anything (the caller's policy
callbacks, a count of content): whatever it saw is only used if the key is still at the
`rev` it was read at when the write lands.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from server.code.app.index.store_control.keeper import state
from server.code.app.index.store_control.rows import eligible, members
from server.code.store.index.store_control import StoreKey
from server.core import control_state
from server.core.ch import sequential_reads
from server.core.control_state import Change, Done, keep, write

# The store lock: one writer of a store's content at a time (a sweep, a copy, a purge, a
# publish); renewed while held. It orders content work, never control state.
LEASE_TTL_S = 60.0  # not a setting: the lease takeover protocol between replicas


def store_lease_name(org: str, store: str) -> str:
    return f"code_store:{org}:{store}"


async def key_states(repo: Any) -> list[StoreKey]:
    """Every key, read now."""
    with sequential_reads():  # a lagging replica must not hand a process a key older than its flags
        keys: list[StoreKey] = await repo.store_keys()
    return keys


async def registry_rows(repo: Any) -> list[dict[str, Any]]:
    """The rows of every key (a repository's and its members'), inactive ones included."""
    return [r for sk in await key_states(repo) for r in state.flatten(sk)]


async def locate(repo: Any, org: str, namespace: str) -> StoreKey | None:
    """The key holding `namespace`: as a member, or as the store's own name."""
    for sk in await key_states(repo):
        if sk.body.get("org") != org:
            continue
        if namespace in sk.body["members"] or sk.body["repository"].get("namespace") == namespace:
            return sk
    return None


async def eligible_members(org: str, store: str, *, repo: Any | None = None) -> list[str]:
    """The members of `store` that qualify to share it now, from a fresh registry read."""
    rows = await registry_rows(default_repo(repo))
    return await eligible(org, members(rows, org, store))


class _RepoKeys:
    """The key statements of a repository (a `CodeRepo`, or a stand-in in a test), as the
    generic layer's `mutate` asks for them. A write answered not landed tells the fence so
    (`Fence.write_not_landed`): the switch the fence was told to expect is not in the key."""

    def __init__(self, repo: Any, fence: Any | None = None) -> None:
        self._repo = repo
        self._fence = fence

    async def read(self, key: str) -> StoreKey | None:
        found: StoreKey | None = await self._repo.store_key(key)
        return found

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        written = await self._repo.create_store_key(key, body)
        if written is False:
            if self._fence is not None:
                self._fence.write_not_landed()
            return False
        return int(written)

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        landed = bool(await self._repo.cas_store_key(key, rev, gen, body))
        if not landed and self._fence is not None:
            self._fence.write_not_landed()
        return landed


async def mutate[T](
    repo: Any,
    key: str,
    decide: Callable[[StoreKey | None], Awaitable[Change[T]]],
    *,
    fence: Any | None = None,
) -> Done[T]:
    """Change `key` of a store (`control_state.mutate`): read it, `decide` the new body, write
    it with one compare-and-set on the `rev` read, and decide again from the new read when it
    lost. `fence`, a toggle's hold on its member's entry, is told before each write that the
    switch may land from here on, so it never lets the entry go before the fleet has read the
    revision it waits for; a write answered not landed clears that pending mark again, and
    each attempt starts with no pending switch of its own."""

    async def attempt(cur: StoreKey | None) -> Change[T]:
        if fence is not None:
            fence.write_not_landed()  # this attempt has not sent a write yet
        return await decide(cur)

    return await control_state.mutate(
        _RepoKeys(repo, fence),
        key,
        attempt,
        before_write=fence.switch_started if fence is not None else None,
    )


def default_repo(repo: Any | None) -> Any:
    """`repo`, or a `CodeRepo` over the process's client."""
    if repo is not None:
        return repo
    from server.code.store.index import CodeRepo

    return CodeRepo()


def grace_s() -> float:
    """How long an intent pins its path (`code_store_intent_grace_seconds`)."""
    from server.settings import settings

    return float(settings.code_store_intent_grace_seconds)


__all__ = [
    "LEASE_TTL_S",
    "Change",
    "Done",
    "default_repo",
    "eligible_members",
    "grace_s",
    "keep",
    "key_states",
    "locate",
    "mutate",
    "registry_rows",
    "store_lease_name",
    "write",
]
