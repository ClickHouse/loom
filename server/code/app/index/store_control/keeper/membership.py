"""A store's membership as Keeper keeps it: the erasure saga's release, succession and
forget steps, a pinned member's withdrawal and the reap of a store no member names.

A change of the key is one compare-and-set (`registry.mutate`). Where the content is changed
as well, the order is the key's intent first, the content idempotently, the key's completion
last: the forget of a last member marks the store `retiring` (and the member inactive) in one
write, purges the content, recounted to zero, and makes the repository inactive in a second
write. A crash between the two leaves a key that names the unfinished step, and the sweep
(`reap_memberless`) or the forget's own retry finishes it; a join, a backfill or a revival
that reads a `retiring` store refuses. The content work itself runs under the store's lease,
which orders it against the writers of the same content, never the control state.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any

from server.code.app.index.store_control.keeper import state
from server.code.app.index.store_control.keeper.registry import (
    LEASE_TTL_S,
    Change,
    default_repo,
    grace_s,
    keep,
    locate,
    mutate,
    registry_rows,
    store_lease_name,
    write,
)
from server.code.app.index.store_control.rows import (
    belonging,
    eligible,
    member_row,
    members,
    store_named_by,
)
from server.code.domain.index import stores
from server.code.store.index.store_control import StoreKey
from server.code.store.index.store_reclaim import mark_now
from server.core import leases

logger = logging.getLogger("loom.code_index.store_membership")


class StoreRowsLeft(RuntimeError):
    """A release left store rows nobody names, unpinned, written before it marked: rows
    its own reclaim should have taken (a writer that raced the mark). The saga retries
    the step; a row a young intent pins is not this (the sweep reclaims it later)."""


def _store_lock(org: str, store: str) -> Any:
    from server.settings import settings

    return leases.cluster_lease(
        store_lease_name(org, store),
        ttl_s=LEASE_TTL_S,
        wait_s=settings.code_store_lease_wait_seconds,
    )


async def release_member(
    org: str,
    namespace: str,
    *,
    repo: Any | None = None,
    leaving: Iterable[str] = (),
) -> int:
    """The saga's `code_store.release` for one erased member, after its purge: under the
    store's lease, reclaim every store row nobody names now (a new generation, marked
    and swept at once), delete the store's insert-fed statistics rows, refresh the views
    and recount the store's statistics over the members left. Raises StoreRowsLeft while
    a row nobody names, unpinned and written before the mark, survives, so the step is
    retried until the erased member's content is gone. Idempotent: a resumed step marks
    and reclaims again. Returns the store rows reclaimed.

    `leaving` names the other namespaces the same saga erases: the registry lists them
    active until `forget`, and they are not members left.

    When no member is left no row is named: every row of the store goes, whatever its
    version or intent, so the repository's content does not outlive its last branch and a
    branch added again starts clean (`forget` writes the repository inactive, the
    tombstone a re-add revives for its name and `id_seed`, which stay).

    The erased namespace's bindings leave first: its purge deletes its partition of
    the member table, and a namespace deactivated before that purge ran keeps its
    bindings, which would keep the store's rows named by a member the registry no
    longer lists. Dropping them here makes the accounting the same whichever step ran.
    """
    from server.code.app.index.retire import refresh_code_views

    repo = default_repo(repo)
    m = member_row(await registry_rows(repo), org, namespace)
    store = store_named_by(m)
    if m is None or not m.get("active") or not store:
        return 0
    async with _store_lock(org, store):
        # Read again under the lock: the first read may predate a wait behind a sweep
        # pass, and a member that joined meanwhile is one left. The members and the
        # toggles beside them are one read of the key.
        rows = await registry_rows(repo)
        await repo.drop_member_rows(org, namespace)
        going = {namespace, *leaving}
        left = [n for n in belonging(rows, org, store) if n not in going]
        if not left and not _moving_out_of(rows, org, store, going):
            # The last member of the store is leaving it and nothing names a row: the
            # store's content goes with it, not only what a marked reclaim would reach.
            return await _purge_store(repo, org, store)
        # A generation of its own, marked now: the sweep's open mark is as old as its last
        # pass, and rows written since would sit above it, out of the reclaim and out of the
        # leftover check below. Writers are held back by intents and `adoptable`, not by age.
        mark = mark_now(await repo.store_mark(org, store))
        await repo.set_store_mark(org, store, mark)
        reclaimed = await repo.reclaim_store_rows(org, store, mark.mark_version, grace_s())
        await repo.delete_store_view_stats(org, store)
        await refresh_code_views(repo._ch)
        readers = [n for n in left if n in set(members(rows, org, store))]
        await repo.recompute_store_stats(org, store, await eligible(org, readers))
        await repo.set_store_mark(org, store, replace(mark, open=False))
        if pinned := await repo.store_rows_unnamed_before(org, store, mark.mark_version, grace_s()):
            raise StoreRowsLeft(f"{pinned} store row(s) nobody names are still pinned; retry")
    return sum(reclaimed.values())


def _moving_out_of(rows: list[dict[str, Any]], org: str, store: str, going: set[str]) -> bool:
    """A live member (not in `going`) whose move out of `store` has not finished: from its
    switch its registry entry names no store, but a process that has not read the switch
    still reads it through the store's chunks until the move drops its member rows. The
    move's step is in the member's entry (`copy` until the switch, `switched` after it), so
    the entry and the step are one read, and a member the registry names `store` is one
    left, so a `copy` found here is one whose switch is in."""
    return any(
        r.get("row_kind") == stores.MEMBER_ROW
        and str(r["org"]) == org
        and str(r["namespace"]) not in going
        and r.get("active")
        and (r.get("toggle") or {}).get("kind") == state.MOVE
        and (r.get("toggle") or {}).get("store") == store
        for r in rows
    )


async def _purge_store(repo: Any, org: str, store: str) -> int:
    """Every row `store` holds goes, whatever its version or intent: its chunk tables, the
    member rows that bind to it (each recounted to zero, `StoreRowsRemain` while one
    stays), the statistics the views wrote under its name, its intents and its state.
    Returns the chunk rows deleted. Under the store's lease, once nothing names a row."""
    from server.code.app.index.retire import refresh_code_views

    dropped = await repo.drop_store_content(org, store)
    await repo.delete_store_view_stats(org, store)
    await refresh_code_views(repo._ch)
    await repo.delete_store_intents(org, store)
    await repo.delete_store_state(org, store)
    return sum(dropped.values())


async def succeed_trunk(org: str, namespace: str, *, repo: Any | None = None) -> int:
    """The saga's `code_store.succession`, before the purge: when `namespace` is its
    repository's trunk and other internal members remain, the role moves to the one
    naming the most store chunks (by name on a tie), so the documents and the tracker
    root follow it (`repos.trunk_entry`, `repos.repo_members`). An external member
    takes the role only when an operator names it. Returns 1 when the role moved.
    A namespace the registry snapshot holds as no repository's trunk is passed over
    without a read; before the snapshot's first read the registry is read."""
    if not stores.stores_unread() and stores.recorded_trunk(org, namespace) != namespace:
        return 0
    repo = default_repo(repo)
    sk = await locate(repo, org, namespace)
    if sk is None:
        return 0

    async def decide(cur: StoreKey | None) -> Change[int]:
        if cur is None:
            return keep(0)
        m, head = cur.body["members"].get(namespace), cur.body["repository"]
        if m is None or not m.get("active"):
            return keep(0)
        if not head.get("active") or head.get("trunk_namespace") != namespace:
            return keep(0)
        others = [
            ns
            for ns, o in cur.body["members"].items()
            if o.get("active") and ns != namespace and not o.get("external")
        ]
        if not others:
            return keep(0)
        # The repository's store, not the one the member reads: a pinned trunk (the one a
        # conversion makes) reads none, and the heir is the member naming the most of its chunks.
        held: dict[str, int] = {}
        if store := store_named_by({**m, "repository": head["namespace"]}) or head["namespace"]:
            _, held, _ = await repo.store_shape(org, store)
        heir = max(others, key=lambda ns: (held.get(ns, 0), _neg(ns)))
        body = state.edited(cur.body)
        body["repository"]["trunk_namespace"] = heir
        body["repository"]["updated_at"] = state.now()
        return write(body, 1)

    return (await mutate(repo, sk.key, decide)).result


def _neg(name: str) -> tuple[int, ...]:
    """Sorts names in reverse, so `max` picks the first name on a tie."""
    return tuple(-ord(c) for c in name)


async def forget_member(org: str, namespace: str, *, repo: Any | None = None) -> int:
    """The saga's `code_store.forget`, the last Loom step: the member's entry is made
    inactive, and its repository's when no member is left. That decision is one write
    of the key (`retiring`, with the member inactive), and the repository's content goes
    next (`_purge_store`, recounted to zero) before a second write retires the repository:
    a last member that had moved out to rows of its own names no store, so its release
    purged nothing, and two erasures that each saw the other active are decided by the
    write that lands first. A repository left with no member names no trunk:
    `trunk_namespace` goes empty, so nothing reads the store through a namespace that is
    gone. Returns the rows written."""
    repo = default_repo(repo)
    sk = await locate(repo, org, namespace)
    if sk is None:
        return 0

    async def intend(cur: StoreKey | None) -> Change[tuple[int, str]]:
        if cur is None:
            return keep((0, ""))
        m, head = cur.body["members"].get(namespace), cur.body["repository"]
        if m is None:
            return keep((0, ""))
        if not m.get("active"):
            # A forget retried after the first write: the retirement it began is its own
            return keep((0, head["namespace"] if head.get("retiring") else ""))
        body = state.edited(cur.body)
        body["members"][namespace].update(active=False, toggle=None, joining=False)
        body["members"][namespace]["updated_at"] = state.now()
        last = head.get("active") and not state.live_members(body)
        if last:
            body["repository"]["retiring"] = True
            body["repository"]["updated_at"] = state.now()
        return write(body, (1, head["namespace"] if last else ""))

    written, retiring = (await mutate(repo, sk.key, intend)).result
    if retiring:
        written += await _retire(repo, sk.key, org, retiring)
    return written


async def _retire(repo: Any, key: str, org: str, store: str) -> int:
    """The store marked `retiring`: its content goes, and then the repository is made
    inactive with no trunk. Idempotent, repeated by the forget's retry and by the sweep."""
    async with _store_lock(org, store):
        await _purge_store(repo, org, store)

    async def complete(cur: StoreKey | None) -> Change[int]:
        if cur is None or not cur.body["repository"].get("retiring"):
            return keep(0)
        if state.live_members(cur.body):  # a member the retirement does not own: not retired
            body = state.edited(cur.body)
            body["repository"]["retiring"] = False
            return write(body, 0)
        body = state.edited(cur.body)
        body["repository"].update(active=False, retiring=False, trunk_namespace="")
        body["repository"]["updated_at"] = state.now()
        return write(body, 1)

    return (await mutate(repo, key, complete)).result


async def withdraw_member(org: str, namespace: str, *, repo: Any | None = None) -> int:
    """A pinned member that is not eligible to share leaves its store: the release of an
    erased member (`release_member`: its member rows dropped, every store row nobody
    names reclaimed, the statistics recounted), then its published mark reset, so that
    the publish after it becomes eligible again writes the whole member. The member keeps
    its own chunk rows and reads them as before. Returns the store rows reclaimed;
    OVERLOADED while an ingest pass of the member holds its entry lease (the next sweep
    withdraws it)."""
    from server.code.app.index import store_publish
    from server.code.app.index.store_control.keeper import fence as entry_fence

    repo = default_repo(repo)
    # Under the member's entry lease, so that no pass of it is publishing meanwhile: a pass
    # that holds the lease is waited for by the next sweep.
    async with entry_fence.fenced(org, namespace, wait_s=0.0):
        # First: the release drops the member's bindings before it can fail, and a member
        # left with none is not withdrawn again, so the publish that follows its return to
        # eligibility must already be whole. A publication stamps the mark when it ends.
        await repo.set_state(org, namespace, store_publish.MARK_KEY, "0")
        await repo.set_state(org, namespace, store_publish.MARKER_KEY, "")
        await repo.set_state(org, namespace, store_publish.CURSOR_KEY, "")
        reclaimed = await release_member(org, namespace, repo=repo)
    return reclaimed


async def reap_memberless(
    rows: list[dict[str, Any]], *, repo: Any | None = None, now: datetime | None = None
) -> list[tuple[str, str]]:
    """Take back every active repository no active member names, with its content and its
    state rows: the retirement a forget began and did not finish (`retiring`), and a store
    whose members all left some other way. A creation writes the repository with its first
    member in one write, so no half-made store is waiting here, and `now` is no longer
    asked for a grace (it stays for the contract). The first write marks the store
    `retiring` (and refuses where a member joined meanwhile); the rest is `_retire`.
    Returns the `(org, store)` pairs taken back."""
    del now
    repo = default_repo(repo)
    reaped: list[tuple[str, str]] = []
    for row in rows:
        if not row.get("active") or row.get("row_kind") != stores.REPOSITORY_ROW:
            continue
        org, store = str(row["org"]), str(row["namespace"])
        named = any(
            r.get("row_kind") == stores.MEMBER_ROW
            and str(r["org"]) == org
            and r.get("active")
            and str(r.get("repository") or "") == store
            for r in rows
        )
        key = str(row.get("key") or "")
        if named or not key:
            continue
        try:
            await _take_back(repo, key, org, store)
        except Exception as e:  # noqa: BLE001 — one row's failure never stops the others
            logger.warning("store reap: %s failed: %s: %s", store, type(e).__name__, e)
            continue
        reaped.append((org, store))
    return reaped


async def _take_back(repo: Any, key: str, org: str, store: str) -> None:
    """The intent of a reap, then its content (no member names the store, so every row it
    holds is unreferenced, the member rows that bind chunks to it included), then `_retire`'s
    completion."""

    async def intend(cur: StoreKey | None) -> Change[bool]:
        if cur is None or not cur.body["repository"].get("active"):
            return keep(False)
        if state.live_members(cur.body):
            return keep(False)
        if cur.body["repository"].get("retiring"):
            return keep(True)
        body = state.edited(cur.body)
        body["repository"]["retiring"] = True
        body["repository"]["updated_at"] = state.now()
        return write(body, True)

    if (await mutate(repo, key, intend)).result:
        await _retire(repo, key, org, store)


__all__ = [
    "StoreRowsLeft",
    "forget_member",
    "reap_memberless",
    "release_member",
    "succeed_trunk",
    "withdraw_member",
]
