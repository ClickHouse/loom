"""A member with content of its own joins its repository's store once it may share.

A branch added while its repository was `approval` (or restricted) is a member of the
repository's store with `store=''` and no pin: it keeps chunk rows of its own and no
member row names them. So is one the sweep moved out when it stopped being eligible. The
reverse path exists (`move`); this is the forward one. When the member is eligible
to share and the store admits it (the scan factor is at or below the admission mark), the
sweep turns it into a store reader with the mechanisms a pin and an unpin already are, and
adds no move of its own:

1. pin (`pin.pin`, `joining=True`): the member becomes a pinned member, which keeps
   reading its own rows. The entry's `joining` mark is written in the same compare-and-set
   as the pin, so that only a member this path pinned is unpinned by it: an operator pin
   writes `joining=False` and a branch an operator pinned stays pinned.
2. publish (`store_publish.publish`, whole): member rows naming its chunks, the store rows
   the store lacks, vectors copied. A publication cut at its batch budget continues on
   the next sweep.
3. unpin (`pin.unpin`): its reads go through the store, and its own rows are dropped
   only once the store names every chunk it holds (`pin._in_step`) and the fleet has
   read the switch, under the member's entry lease like any toggle.

The member answers the three read ops the same at every step: its own rows until the
unpin, the store's rows, the same chunks, after it. Each step is idempotent and resumes
from the entry (its mapping and its `joining` mark), so a failed step is repeated by the
next sweep. A member that stops being eligible meanwhile is left where it is (a pinned member
that published is withdrawn by the sweep as any pinned member is).
"""

from __future__ import annotations

import logging
from typing import Any

from server.code.app.index.entry_lock import EntryLockHeld, EntryLockUnavailable
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.code.app.index.store_control.keeper import state
from server.code.app.index.store_control.keeper.registry import (
    Change,
    keep,
    locate,
    mutate,
    registry_rows,
    write,
)
from server.code.domain.index import stores
from server.code.store.index.store_control import StoreKey

logger = logging.getLogger("loom.code_index.store_join")

# What one step answers.
PINNED, PUBLISHING, JOINED, WAITING = "pinned", "publishing", "joined", "waiting"


def waiting(rows: list[dict[str, Any]], org: str, store: str) -> list[str]:
    """The active members of `store` with content of their own that no entry has made a
    pinned or store-reading member yet: `store=''`, unpinned, internal."""
    return sorted(
        str(r["namespace"])
        for r in rows
        if r.get("active")
        and r.get("row_kind") == stores.MEMBER_ROW
        and str(r["org"]) == org
        and str(r.get("repository") or "") == store
        and not r.get("store")
        and not r.get("pinned")
        and not r.get("external")
    )


def marked(rows: list[dict[str, Any]], org: str, store: str) -> list[str]:
    """The active members of `store` this path pinned and has not finished: they carry
    the `joining` mark and are pinned, or reading the store with the mark not yet
    cleared."""
    return sorted(
        str(r["namespace"])
        for r in rows
        if r.get("active")
        and r.get("row_kind") == stores.MEMBER_ROW
        and str(r["org"]) == org
        and str(r.get("repository") or "") == store
        and r.get("joining")
    )


async def _mark(repo: Any, org: str, ns: str, joining: bool) -> None:
    """The entry's `joining` mark set or cleared, one write of the key."""
    sk = await locate(repo, org, ns)
    if sk is None:
        return

    async def decide(cur: StoreKey | None) -> Change[None]:
        m = None if cur is None else cur.body["members"].get(ns)
        if cur is None or m is None or bool(m.get("joining")) == joining:
            return keep(None)
        body = state.edited(cur.body)
        body["members"][ns]["joining"] = joining
        return write(body, None)

    await mutate(repo, sk.key, decide)


async def step(org: str, ns: str, *, repo: Any) -> str:
    """One step of joining member `ns` to its store, the next one it is owed: `pinned`
    after the pin, `publishing` while its publication is cut or its content is not all
    named yet, `joined` once it reads the store, `waiting` when it cannot advance now
    (a pass holds its entry lease, the fleet has not read the switch). Raises what the
    step raised; the sweep logs it and the next sweep repeats the step."""
    from server.code.app.index import store_publish
    from server.code.app.index.store_control.contract import PINNED as POSITION_PINNED
    from server.code.app.index.store_control.contract import UNPINNED
    from server.code.app.index.store_control.keeper import pin
    from server.code.app.index.store_control.rows import member_row
    from server.settings import settings

    row = member_row(await registry_rows(repo), org, ns)
    if row is None or not row.get("active") or row.get("external"):
        return WAITING
    if not row.get("pinned"):
        if row.get("store"):
            await _mark(repo, org, ns, False)
            return JOINED
        # The joining mark is written atomically by the pin's own compare-and-set: a
        # failure leaves no mark a later operator pin could inherit.
        if await pin.pin(org, ns, repo=repo, joining=True) != POSITION_PINNED:
            return WAITING
        return PINNED
    if not row.get("joining"):
        return WAITING
    try:
        # Held as the sweep's `_pinned_moves` holds its publication: a pass, a pin, an
        # unpin or a withdrawal neither runs meanwhile nor straddles the publish.
        async with entry_fence.member_write(org, ns):
            published = await store_publish.publish(
                org,
                ns,
                full=True,
                repo=repo,
                max_batches=int(settings.code_store_publish_batches_per_pass),
            )
    except (EntryLockHeld, EntryLockUnavailable):
        return WAITING
    if not published.done:
        return PUBLISHING
    if await pin.unpin(org, ns, repo=repo) != UNPINNED:
        return WAITING
    await _mark(repo, org, ns, False)
    logger.info("store join: %s now reads its store", ns)
    return JOINED


async def advance(org: str, ns: str, *, repo: Any) -> str:
    """Steps member `ns` as far as one sweep takes it: after the pin, the publication and
    the unpin follow at once."""
    out = await step(org, ns, repo=repo)
    return await step(org, ns, repo=repo) if out == PINNED else out
