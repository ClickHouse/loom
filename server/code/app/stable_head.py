"""A result built at one indexed head: built again when the head moved during the build,
and kept by a cache only when nothing degraded it. For an entry another Loom instance
indexes, a shipment applied during the build counts as a moved head, and nothing is
built while one is half applied."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from server.code.app import shipments
from server.code.domain.index.state import IndexState
from server.code.store.index import CodeRepo
from server.core.errors import BackendUnavailableError, OverloadedError
from server.observability import degradations
from server.settings import settings


async def indexed_head(repo: CodeRepo, org: str, ns: str) -> str:
    """The namespace's indexed head: a point read, or for an entry another Loom instance
    indexes the head the call's read before names (`watch_before`)."""
    if not shipments.external(org, ns):
        return await repo.get_state(org, ns, "git_head") or ""
    return (await watch_before(repo, org, ns)).head


async def indexed_state(repo: CodeRepo, org: str, ns: str) -> IndexState:
    """The namespace's state rows: a read, or for an entry another Loom instance indexes
    the call's newest state read's."""
    if not shipments.external(org, ns):
        return await repo.all_state(org, ns)
    rnd = await shipments.begin(repo, org, [ns])
    state = rnd.latest(ns) if rnd is not None else None
    if state is None:
        raise unread()
    return state


async def watch_before(repo: CodeRepo, org: str, ns: str) -> shipments.ShipmentWatch:
    """The watch of the call's read before of an entry another Loom instance indexes (made
    here when there is none). A failed read refuses: the head cannot be trusted."""
    rnd = await shipments.begin(repo, org, [ns])
    watch = rnd.watch(ns) if rnd is not None else shipments.ShipmentWatch(unread=True)
    if watch.unread:
        raise unread()
    return watch


def kept_under(org: str, ns: str, head: str) -> str:
    """What a result built at `head` is kept under: the head, and for an entry another
    Loom instance indexes the shipment applied last, which a snapshot of the head's own
    commit moves alone."""
    rnd = shipments.current(org)
    if rnd is None or not rnd.covers(ns):
        return head
    return f"{head}/{rnd.watch(ns).applied}"


async def at_stable_head[T](
    repo: CodeRepo,
    org: str,
    ns: str,
    build: Callable[[str], Awaitable[T]],
    *,
    what: str,
    head: str | None = None,
) -> tuple[T, str, bool]:
    """(value, head, keepable): `build(head)` at the namespace's indexed head, retried up
    to `code_map_render_attempts` times while the head moves under it. `head` is one the
    caller has just read (to look up its cache), which the first attempt builds at; every
    other attempt reads the head again. Each attempt's degradation notes are its own: a
    retried attempt's are dropped, and the served one's reach the response only when it
    degraded, which also makes it not keepable. Raises a retryable OverloadedError naming
    `what` when the head never held still."""
    if shipments.external(org, ns):
        return await _at_stable_shipment(repo, org, ns, build, what=what)
    for _ in range(settings.code_map_render_attempts):
        if head is None:
            head = await repo.get_state(org, ns, "git_head")
        with degradations.scoped() as noted:
            value = await build(head)
            kept = degradations.keepable()
        # A completed index advance, not a snapshot of its progressive writes.
        if await repo.get_state(org, ns, "git_head") != head:
            head = None
            continue
        if not kept:
            degradations.restore(noted)
        return value, head, kept
    raise OverloadedError(f"Repository index changed while {what}; retry shortly.")


async def _at_stable_shipment[T](
    repo: CodeRepo, org: str, ns: str, build: Callable[[str], Awaitable[T]], *, what: str
) -> tuple[T, str, bool]:
    """`at_stable_head` for an entry another Loom instance indexes: each attempt builds at
    the head of the newest state read, then reads the state again (one statement).
    Refuses while a shipment is half applied."""
    rnd = await shipments.begin(repo, org, [ns])
    assert rnd is not None  # the entry is external, so the round covers it
    for _ in range(settings.code_map_render_attempts):
        before = await watch_before(repo, org, ns)
        if before.unfinished:
            raise unfinished(what)
        with degradations.scoped() as noted:
            value = await build(before.head)
            kept = degradations.keepable()
        await rnd.settle([ns])
        later = rnd.after[ns]
        if later is None:
            raise unread()
        if before.moved(shipments.watch_of(later)):
            rnd.before[ns] = later  # the next attempt starts from this read
            continue
        if not kept:
            degradations.restore(noted)
        rnd.built.setdefault(ns, before)
        return value, before.head, kept
    raise OverloadedError(f"Repository index changed while {what}; retry shortly.")


def unfinished(what: str) -> OverloadedError:
    """The refusal of an answer that cannot be told from a half-applied shipment."""
    # An apply runs in passes, and the mark of one that failed stays until a complete
    # snapshot is applied.
    return OverloadedError(
        f"A shipped index is half applied to the repository; retry {what} once the "
        "shipment is applied, or once a complete snapshot is shipped if it failed.",
        retry_after_s=60,
        reason=shipments.SHIPMENT_UNFINISHED,
    )


def unread() -> BackendUnavailableError:
    """The refusal of an answer whose state read of an entry another Loom instance indexes
    failed: neither its head nor its shipments are known."""
    return BackendUnavailableError(
        "The repository's index state could not be read; retry shortly.", retry_after_s=1
    )
