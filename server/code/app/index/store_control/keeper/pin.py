"""Pin and unpin a member of a repository's store (`code.repo.pin`).

A pinned member reads chunk rows of its own, plain, no join; an unpinned member reads the
store through its member rows. Both name their store rows by member rows, so toggling
never moves a store row, and reads answer the same before and after.

1. Pin: the store rows the member names are copied into its own namespace through its
   view (`move.copy_member_content`), the `store_member` flag goes false, and one write of
   the store's key makes the member's entry pinned, naming no store to read. The member rows
   stay: they are what keeps the store rows the member names alive. Reads switch to the own
   rows once a process maps the member as pinned; until then a process reads through the
   store and answers the same.
2. Unpin: one write of the key names the store in the entry again, unpinned, and records the
   unpin as the entry's toggle with the key's revision of that write, and the flag goes true.
   Own rows are the same chunks the member rows name, so they are dropped, but only once
   every live process reports that revision (`fleet.reached`): a process still mapping the
   member as pinned reads them. The toggle carries the switch across passes and the sweep
   resumes it. A member whose own rows read other content or lines than the rows it names is
   refused (`_in_step`): dropping its own rows would change what it reads.

Both run only while every live process reads stores (`fleet.require_fleet_reads_stores`,
as for adding a shared-only branch and creating a store): an unpinned member is read through
the store, and a build that predates the keys never reports a revision, so the lease a
toggle hands on until the fleet has read its switch would stay held for as long as that
process lives. OVERLOADED (retry) while one is registered.

Both hold the member's entry lease (`fence`) from before the copy, or the check of the
rows, until the fleet has read the switch, and an unpin drops the own rows under it: an
ingest pass of the member neither runs under the mapping the switch replaces nor straddles
the switch, so no write of it is lost to the copy or to the drop. A toggle that finds the
lease held by a pass waits for it (`code_store_lease_wait_seconds`) and answers OVERLOADED
when the pass in flight runs longer; a pass that starts meanwhile is not told to leave the
entry, so a retry waits for it in turn; the resume of a pending unpin only tries once. A
member the sweep is moving out of its store (`move`) is the move's until the move ends:
a pin answers OVERLOADED, and a move that finds the member pinned drops its toggle and copies
nothing. A member's read path is the store registry's (`stores.store_of`); the `store_member`
flag the toggles write is what a build that reads no store goes by, and this build refuses a
chunk read of a flagged member its registry cannot place (`store_members`). An unpin of a
member the store cannot share (an outside grant reaches it) is refused as such: it was never
published, so no pass makes its rows in step.
"""

from __future__ import annotations

import logging
from typing import Any

from server.code.app.index.store_control.contract import PINNED, SWITCHING, UNPINNED
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.code.app.index.store_control.keeper import fleet, state
from server.code.app.index.store_control.keeper.registry import (
    Change,
    keep,
    locate,
    mutate,
    write,
)
from server.code.store.index.store_control import StoreKey
from server.core.errors import OverloadedError, ValidationError
from server.settings import settings

logger = logging.getLogger("loom.code_index.store_pin")

SWITCHED = state.SWITCHED


async def _in_step(org: str, ns: str, repo: Any) -> bool:
    """What the member reads from its own rows is what its member rows name: every live
    chunk it holds has a member row with the same path, content, lines, kind and commit,
    and no member row names one it does not hold. The chunk ids are not compared: a branch
    the upgrade backfill joined keeps ids of its own seed while its member rows name the
    store's, and a member's reads do not show the id."""
    return bool(await repo.own_rows_in_step(org, ns))


async def _member(org: str, ns: str, repo: Any) -> tuple[StoreKey, dict[str, Any], str]:
    """The member's key and entry, read now, and its repository's store."""
    sk = await locate(repo, org, ns)
    row = None if sk is None else sk.body["members"].get(ns)
    if sk is None or row is None or not row.get("active") or not row.get("repository"):
        raise ValidationError(f"{ns} is not a member of a repository's store", code="NOT_A_MEMBER")
    if row.get("external"):
        raise ValidationError(
            f"{ns} keeps content of its own outside the store", code="NOT_A_MEMBER"
        )
    return sk, row, str(row["repository"])


def _refuse_while_toggling(ns: str, toggle: dict[str, Any] | None) -> None:
    """A member the sweep is moving out of its store is the move's until the move ends: a
    pin would copy the store's rows over rows of its own that the move wrote since, and the
    move's last step drops the member rows the pin's entry names. A member being unpinned is
    the unpin's until it has dropped its own rows."""
    if toggle is None:
        return
    if toggle["kind"] == state.UNPIN:
        raise OverloadedError(f"{ns} is being unpinned; retry when it is done")
    raise OverloadedError(f"{ns} is moving out of its store; retry when it is done")


async def _switch(repo: Any, key: str, decide: Any, fence: entry_fence.Fence) -> Any:
    """The write that changes a member's mapping: one compare-and-set of its store's key, with
    the entry fence told before it is sent (`registry.mutate`)."""
    return await mutate(repo, key, decide, fence=fence)


async def _restat(org: str, store: str, repo: Any) -> None:
    """The store's statistics over the members that read it, and the views that
    replace a table whole, rebuilt from the rows that are there now."""
    from server.code.app.index.retire import refresh_code_views
    from server.code.app.index.store_control.keeper.registry import eligible_members

    await repo.recompute_store_stats(org, store, await eligible_members(org, store, repo=repo))
    await refresh_code_views(repo._ch)


async def pin(org: str, ns: str, *, repo: Any, joining: bool = False) -> str:
    """Pin member `ns`: its own rows, read plain. Returns `pinned` once every live process
    maps it as pinned, `unpinning` (a switch still being read, the one token both toggles
    answer by) while a process does not yet, for the call that switched; the lease stays
    held until they do. A repeated call finds it pinned and answers so. Idempotent.
    `joining` marks the pin as the join sweep's own (`join.step`); an operator pin leaves
    it false, clearing a stale mark a failed join could have left behind."""
    sk, row, _ = await _member(org, ns, repo)
    if row.get("pinned"):
        return PINNED
    # Before the lease: a build that does not report a key revision would keep it, held
    # for the hand-off, for as long as that process lives.
    await fleet.require_fleet_reads_stores(repo._ch)
    _refuse_while_toggling(ns, state.toggle_of(sk.body, ns))
    async with entry_fence.fenced(org, ns, wait_s=settings.code_store_lease_wait_seconds) as fence:
        # Under the lease: no pass of the member runs, and the key is read again.
        sk, row, store = await _member(org, ns, repo)
        if row.get("pinned"):
            return PINNED
        _refuse_while_toggling(ns, state.toggle_of(sk.body, ns))
        await _copy(org, ns, store, repo)
        await repo.set_store_member_flag(org, ns, False)

        async def decide(cur: StoreKey | None) -> Change[None]:
            m = None if cur is None else cur.body["members"].get(ns)
            if cur is None or m is None or not m.get("active"):
                raise ValidationError(f"{ns} is not a member of a repository's store")
            _refuse_while_toggling(ns, state.toggle_of(cur.body, ns))
            if m.get("pinned"):
                return keep(None)
            body = state.edited(cur.body)
            body["members"][ns].update(store="", pinned=1, joining=joining, updated_at=state.now())
            return write(body, None)

        # Held until every process reads the switch: one that began a pass under the old
        # mapping would otherwise write member rows the copy did not take.
        done = await _switch(repo, sk.key, decide, fence)
        fence.switch_written(repo, sk.key, done.rev)
        await _read_back()
        await _restat(org, store, repo)
        if not await fence.settle():
            return SWITCHING
    logger.info("store pin: %s pinned in %s", ns, store)
    return PINNED


async def _read_back() -> None:
    """The process maps the key it just wrote (flag first, then key, as `read_registry`
    reports a revision only after the flags are read)."""
    from server.code.app.index import repo_registry as reg

    await reg.read_registry()


async def unpin_pending(org: str, ns: str, repo: Any) -> bool:
    """Whether an unpin of `ns` has switched and not finished (a move waits for it)."""
    sk = await locate(repo, org, ns)
    toggle = None if sk is None else state.toggle_of(sk.body, ns)
    return toggle is not None and toggle["kind"] == state.UNPIN


async def _copy(org: str, ns: str, store: str, repo: Any) -> None:
    from server.code.app.index.store_control.keeper import move

    await move.copy_member_content(org, ns, store, repo)


async def unpin(org: str, ns: str, *, repo: Any) -> str:
    """Unpin member `ns`: its reads go through the store again and its own rows are
    dropped. Returns `unpinned` once they are, `unpinning` while a process still maps
    it as pinned (repeat the call, or the sweep finishes it). Idempotent."""
    if await unpin_pending(org, ns, repo):
        return await _resume(org, ns, repo)
    sk, row, _ = await _member(org, ns, repo)
    if not row.get("pinned"):
        return UNPINNED
    async with entry_fence.fenced(org, ns, wait_s=settings.code_store_lease_wait_seconds) as fence:
        # Under the lease: every pass that began under the pinned mapping has ended and
        # published, so the own rows are what the member rows name.
        if await unpin_pending(org, ns, repo):
            return SWITCHING  # another call switched it meanwhile; it finishes it
        sk, row, store = await _member(org, ns, repo)
        if not row.get("pinned"):
            return UNPINNED
        _refuse_while_toggling(ns, state.toggle_of(sk.body, ns))
        await _require_shareable(org, ns)
        if not await _in_step(org, ns, repo):
            raise ValidationError(
                f"{ns} holds rows of its own that its store does not name yet; "
                "unpin it after its next index pass",
                code="MEMBER_ROWS_STALE",
            )
        # An unpinned member is read through the store: only a fleet that reads stores may.
        await fleet.require_fleet_reads_stores(repo._ch)
        await repo.set_store_member_flag(org, ns, True)

        async def decide(cur: StoreKey | None) -> Change[dict[str, Any] | None]:
            m = None if cur is None else cur.body["members"].get(ns)
            if cur is None or m is None or not m.get("active"):
                raise ValidationError(f"{ns} is not a member of a repository's store")
            toggle = state.toggle_of(cur.body, ns)
            if toggle is not None:
                return keep(toggle)  # another call switched it meanwhile
            if not m.get("pinned"):
                return keep(None)
            body = state.edited(cur.body)
            # The switch and the step that finishes it are one write: the toggle names the
            # key's revision of the switch, which the fleet reports before the own rows go.
            switched = {"kind": state.UNPIN, "phase": SWITCHED, "store": store, "rev": cur.rev + 1}
            body["members"][ns].update(store=store, pinned=0, toggle=switched)
            body["members"][ns]["updated_at"] = state.now()
            return write(body, switched)

        done = await _switch(repo, sk.key, decide, fence)
        toggle = done.result
        if toggle is None:
            return UNPINNED
        rev = int(toggle["rev"] or done.rev)
        fence.switch_written(repo, sk.key, rev, then=lambda: _drop(org, ns, repo))
        await _read_back()
        await _restat(org, store, repo)
        if not await fence.settle():
            return SWITCHING
        await _drop(org, ns, repo)
    return UNPINNED


async def _require_shareable(org: str, ns: str) -> None:
    """An unpinned member reads the store, which only a member every reader of which is an
    org-rule reader shares. One that is not never publishes, so its member rows never name
    its own: the rows-in-step check below would refuse it for good, and `unpin it after
    its next index pass` would be false advice."""
    from server.code.store.index import content_store

    if not await content_store.member_eligible(org, ns):
        raise ValidationError(
            f"{ns} cannot read its store: it is restricted or not org-readable, or a grant "
            "outside the org rule reaches it, so it keeps rows of its own; remove that grant or "
            "open its access (code.repo.set_access), let an index pass publish it, then unpin",
            code="MEMBER_NOT_ELIGIBLE",
        )


async def _resume(org: str, ns: str, repo: Any) -> str:
    """Finish an unpin whose switch is recorded: the own rows are dropped once the fleet
    has read it, under the lease. `unpinning` while it has not, or while the call that
    switched (or a pass) still holds the lease."""
    try:
        async with entry_fence.fenced(org, ns, wait_s=0.0) as fence:
            sk = await locate(repo, org, ns)
            toggle = None if sk is None else state.toggle_of(sk.body, ns)
            if sk is None or toggle is None or toggle["kind"] != state.UNPIN:
                return UNPINNED
            # A toggle means the switch is in the key: the lease stays held until the fleet
            # has read it, whichever step below fails.
            fence.switch_started()
            fence.switch_written(
                repo, sk.key, int(toggle["rev"] or sk.rev), then=lambda: _drop(org, ns, repo)
            )
            if not await fence.settle(wait=False):
                return SWITCHING
            await _drop(org, ns, repo)
    except OverloadedError:
        return SWITCHING
    return UNPINNED


async def _drop(org: str, ns: str, repo: Any) -> None:
    """The own rows of an unpinned member, after the fleet has read the switch; then the
    toggle goes."""
    from server.code.app.index.retire import refresh_code_views

    sk = await locate(repo, org, ns)
    toggle = None if sk is None else state.toggle_of(sk.body, ns)
    if sk is None or toggle is None or toggle["kind"] != state.UNPIN:
        return
    row = sk.body["members"][ns]
    if (
        not row.get("active")
        or row.get("pinned")
        or str(row.get("store") or "") != str(toggle["store"])
    ):
        # The member is no longer the one this unpin switched (a move took it out of the
        # store in between): its own rows are the move's copy, not leftovers to drop.
        await _end(repo, sk.key, ns)
        logger.info("store pin: %s changed since its unpin switched; own rows kept", ns)
        return
    await repo.drop_own_chunk_rows(org, ns)
    await refresh_code_views(repo._ch)
    await _end(repo, sk.key, ns)
    logger.info("store pin: %s unpinned in %s, own rows dropped", ns, toggle["store"])


async def _end(repo: Any, key: str, ns: str) -> None:
    async def decide(cur: StoreKey | None) -> Change[None]:
        t = None if cur is None else state.toggle_of(cur.body, ns)
        if cur is None or t is None or t["kind"] != state.UNPIN:
            return keep(None)
        body = state.edited(cur.body)
        body["members"][ns]["toggle"] = None
        return write(body, None)

    await mutate(repo, key, decide)


async def pending(repo: Any) -> list[tuple[str, str]]:
    """Every (org, namespace) with an unpin under way."""
    from server.code.app.index.store_control.keeper.registry import registry_rows

    return sorted(
        (str(r["org"]), str(r["namespace"]))
        for r in await registry_rows(repo)
        if r.get("row_kind") == "member"
        and r.get("active")
        and (r.get("toggle") or {}).get("kind") == state.UNPIN
    )


async def resume_pending(repo: Any) -> list[tuple[str, str]]:
    """Finish every unpin under way whose switch the whole fleet has read; the ones
    still waiting for a process, or that failed, are returned and tried again by the
    next call. The registry refresher calls it every `code_repos_refresh_seconds` on every
    process (the drop is idempotent), the sweep once a pass. The work-refusal gate is the
    passes' too: a shut cell gate resumes nothing, and a suspended org's unpins wait."""
    from server.core import org_registry

    refused = await org_registry.work_refused()
    if refused is None:
        return []
    waiting: list[tuple[str, str]] = []
    for org, ns in await pending(repo):
        if not org_registry.takes_work(org, refused):
            continue
        try:
            result = await unpin(org, ns, repo=repo)
        except Exception as e:  # noqa: BLE001 — an unpin resumes from its toggle next call
            logger.warning("store unpin: %s failed: %s: %s", ns, type(e).__name__, e)
            result = SWITCHING
        if result != UNPINNED:
            waiting.append((org, ns))
    return waiting
