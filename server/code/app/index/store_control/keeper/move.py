"""The eligibility move: a member that no longer shares its store moves out to content
of its own.

A member shares its multi-branch repository's store only while every reader of it is an
org-rule reader and the store's scan factor stays under its eviction mark. One that
fails either (made restricted, granted to a reader outside the org rule, or the member
an eviction picks) answers INDEXING for chunk reads from the moment the per-read check
fails (`content_store.chunk_source`), and the sweep moves it: a durable job whose
progress is the `toggle` of the member's entry in its store's key, so a pass that stops
anywhere resumes.

1. Intent: the entry's toggle becomes `move`/`copy` (one write of the key).
2. Copy, under the store's lease: the member's paths are pinned, then every chunk table
   of the store (primary, prefix twin, each model's vector table) is copied into the
   member's own namespace through the member's view (its lines, kind and commit, ids
   unchanged), one `INSERT … SELECT` per table, each checked by count.
3. Switch: the `store_member` flag is cleared, and one write of the key names no store in
   the entry and moves the toggle to `switched` with the key's revision of that write. Both
   steps hold the member's entry lease (`fence`), until the fleet has read the switch.
4. Once every live process reports that revision of the key (`fleet.reached`), the member
   rows are dropped; until then a process with the old mapping may still read through them.
   The store's statistics are recomputed without the member, the toggle is cleared, and the
   intents expire with the grace; the sweep frees what nobody names.
"""

from __future__ import annotations

import logging
from typing import Any

from server.code.app.index.store_control.keeper import state
from server.code.app.index.store_control.keeper.registry import (
    Change,
    keep,
    locate,
    mutate,
    write,
)
from server.code.domain.index import stores
from server.code.store.index.store_control import StoreKey

logger = logging.getLogger("loom.code_index.store_move")

COPY, SWITCHED = state.COPY, state.SWITCHED
_LEASE_TTL_S = 60.0  # not a setting: the lease takeover protocol between replicas


class MoveCopyMismatch(RuntimeError):
    """A table's copy landed other rows than the member's view held."""


def _toggle(sk: StoreKey | None, ns: str) -> dict[str, Any] | None:
    return None if sk is None else state.toggle_of(sk.body, ns)


async def move_out(org: str, ns: str, *, repo: Any, store: str = "") -> str:
    """One step of moving member `ns` out of its store: the phase it is left in
    (`switched` while processes still map the member to the store, '' when done or
    when `ns` is not a store's member)."""
    sk = await locate(repo, org, ns)
    toggle = _toggle(sk, ns)
    if toggle is not None and toggle["kind"] == state.UNPIN:
        # An unpin that switched owns the member's own rows until it drops them; a copy
        # now would be dropped with them. The sweep calls again once the unpin is done.
        return COPY
    if sk is None:
        return ""
    if toggle is None:
        store = store or stores.store_of(org, ns)
        if not store:
            return ""
        toggle = await _begin(repo, sk.key, ns, store)
        if toggle is None:
            return ""
    if toggle["kind"] != state.MOVE:
        return COPY
    if toggle["phase"] == COPY:
        from server.code.app.index.store_control.keeper import fleet

        if not await fleet.fleet_reads_stores(repo._ch):
            # An older build never reports a key revision: the lease the switch hands
            # on would stay held for as long as it lives. The sweep tries again.
            return COPY
        toggle = await _copy_fenced(org, ns, repo)
    if toggle is not None and toggle["phase"] == SWITCHED:
        return await _finish(org, ns, repo)
    return str(toggle["phase"]) if toggle else ""


async def _begin(repo: Any, key: str, ns: str, store: str) -> dict[str, Any] | None:
    """The move's intent: the entry's toggle names the move and its store, before anything
    is copied. None for a member there is nothing to move: no entry, inactive, pinned or
    with content of its own already."""

    async def decide(cur: StoreKey | None) -> Change[dict[str, Any] | None]:
        m = None if cur is None else cur.body["members"].get(ns)
        if m is None or not m.get("active") or m.get("pinned") or not m.get("store"):
            return keep(None)
        if m.get("toggle"):
            return keep(dict(m["toggle"]))
        assert cur is not None
        body = state.edited(cur.body)
        toggle = {"kind": state.MOVE, "phase": COPY, "store": store, "rev": None}
        body["members"][ns]["toggle"] = toggle
        return write(body, toggle)

    return (await mutate(repo, key, decide)).result


async def copy_member_content(org: str, ns: str, store: str, repo: Any) -> None:
    """Copy the store rows member `ns` names into its own namespace, every chunk table,
    under the store's lease with the member's paths pinned, each table checked by count."""
    from server.code.app.index.store_control.keeper.registry import store_lease_name
    from server.core import leases
    from server.settings import settings

    async with leases.cluster_lease(
        store_lease_name(org, store),
        ttl_s=_LEASE_TTL_S,
        wait_s=settings.code_store_lease_wait_seconds,
    ):
        await repo.pin_store_paths(org, store, await repo.member_paths(org, ns))
        for table in await repo.store_chunk_tables():
            expected, copied = await repo.copy_member_out(org, ns, store, table)
            if copied != expected:
                raise MoveCopyMismatch(f"{table}: {copied} rows copied, the member held {expected}")


async def _clear(repo: Any, key: str, ns: str, rev: int | None = None) -> None:
    """The move's toggle gone from the entry (the move ended, or there is none to run)."""

    async def decide(cur: StoreKey | None) -> Change[None]:
        t = _toggle(cur, ns)
        if cur is None or t is None or t["kind"] != state.MOVE or (rev and t.get("rev") != rev):
            return keep(None)
        body = state.edited(cur.body)
        body["members"][ns]["toggle"] = None
        return write(body, None)

    await mutate(repo, key, decide)


async def _copy_fenced(org: str, ns: str, repo: Any) -> dict[str, Any] | None:
    """The copy and the switch under the member's entry lease (`fence`), held until
    the fleet has read the switch: an ingest pass of the member neither writes member rows
    after the copy nor runs under the mapping the switch replaces. OVERLOADED while a pass
    holds the lease; the move resumes from its toggle."""
    from server.code.app.index import erasing
    from server.code.app.index import repo_registry as reg
    from server.code.app.index.store_control.keeper import fence as entry_fence

    async with entry_fence.fenced(org, ns, wait_s=0.0) as fence:
        # Under the lease, read afresh: a pin that took the lease since the move began
        # holds rows of its own that the copy would overwrite with the store's.
        sk = await locate(repo, org, ns)
        if sk is None:
            return None
        m = sk.body["members"].get(ns)
        toggle = _toggle(sk, ns)
        if m is None or not m.get("active") or m.get("pinned") or toggle is None:
            # Erased (forgotten: the entry is inactive) or pinned since the move was queued:
            # there is no membership to move, and a copy would write the member's row active.
            await _clear(repo, sk.key, ns)
            return None
        if toggle["kind"] != state.MOVE or toggle["phase"] != COPY:
            return toggle  # an unpin took the lease first, or another call switched it
        if await erasing.being_erased(org, ns):
            # Its purge drops the namespace's rows and its forget ends the move: copying in
            # now would write rows into what is being purged.
            return toggle
        store = str(toggle["store"])
        await copy_member_content(org, ns, store, repo)
        await repo.set_store_member_flag(org, ns, False)
        key = sk.key

        async def switch(cur: StoreKey | None) -> Change[dict[str, Any] | None]:
            t = _toggle(cur, ns)
            cm = None if cur is None else cur.body["members"].get(ns)
            if cur is None or cm is None or t is None or t["kind"] != state.MOVE:
                return keep(t)
            if t["phase"] == SWITCHED or not cm.get("store"):
                return keep(t)  # the switch is in: this call or another landed it
            body = state.edited(cur.body)
            body["members"][ns]["store"] = ""
            moved = {"kind": state.MOVE, "phase": SWITCHED, "store": store, "rev": cur.rev + 1}
            body["members"][ns]["toggle"] = moved
            body["members"][ns]["updated_at"] = state.now()
            return write(body, moved)

        # The fence is told before the write (`mutate`): the switch is readable from there on.
        done = await mutate(repo, key, switch, fence=fence)
        toggle = done.result
        rev = int(toggle["rev"]) if toggle and toggle.get("rev") else done.rev
        fence.switch_written(repo, key, rev)
        await reg.read_registry()
        logger.info("store move: %s moved out of %s", ns, store)
        await fence.settle(wait=False)  # the sweep never waits for the fleet
    return toggle


async def _finish(org: str, ns: str, repo: Any) -> str:
    from server.code.app.index.store_control.keeper import fleet
    from server.code.app.index.store_control.keeper.registry import eligible_members

    sk = await locate(repo, org, ns)
    toggle = _toggle(sk, ns)
    if sk is None or toggle is None or toggle["kind"] != state.MOVE:
        return ""
    if toggle["phase"] != SWITCHED:
        return str(toggle["phase"])
    rev = int(toggle["rev"] or 0)
    if not rev or not await fleet.reached(repo, sk.key, rev):
        return SWITCHED
    store = str(toggle["store"])
    await repo.drop_member_rows(org, ns)
    await repo.recompute_store_stats(org, store, await eligible_members(org, store, repo=repo))
    await _clear(repo, sk.key, ns, rev)
    return ""


async def pending(repo: Any) -> list[tuple[str, str]]:
    """Every (org, namespace) with a move under way."""
    from server.code.app.index.store_control.keeper.registry import registry_rows

    return sorted(
        (str(r["org"]), str(r["namespace"]))
        for r in await registry_rows(repo)
        if r.get("row_kind") == stores.MEMBER_ROW
        and r.get("active")
        and (r.get("toggle") or {}).get("kind") == state.MOVE
    )
