"""A result built at one indexed head: built again when the head moved during the build,
and kept by a cache only when nothing degraded it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from server.code.app.common import shipment_marks
from server.code.domain.index.repos import externally_indexed, repo_for_namespace
from server.code.store.index import CodeRepo
from server.core.errors import OverloadedError
from server.observability import degradations
from server.settings import settings


async def marked_head(repo: CodeRepo, org: str, ns: str) -> tuple[tuple[str, str], bool]:
    """((the indexed head, the shipment applied last), whether a shipment is half applied):
    for an entry another Loom instance indexes, its shipment marks as one read
    (`shipment_marks`); for any other, the head's point read, no shipment and False."""
    if not externally_indexed(repo_for_namespace(org, ns)):
        return (await repo.get_state(org, ns, "git_head"), ""), False
    marks = await shipment_marks(repo, org, ns)
    return (marks.head, marks.applied), marks.unfinished


async def at_stable_head[T](
    repo: CodeRepo,
    org: str,
    ns: str,
    build: Callable[[str], Awaitable[T]],
    *,
    what: str,
    head: str | None = None,
    shipments: bool = False,
) -> tuple[T, str, bool]:
    """(value, head, keepable): `build(head)` at the namespace's indexed head, retried up
    to `code_map_render_attempts` times while the head moves under it. `head` is one the
    caller has just read (to look up its cache), which the first attempt builds at; every
    other attempt reads the head again. Each attempt's degradation notes are its own: a
    retried attempt's are dropped, and the served one's reach the response only when it
    degraded, which also makes it not keepable. Raises a retryable OverloadedError naming
    `what` when the head never held still.

    `shipments` is for a result written down under its head (a drafted document), and takes
    no `head`: the head is read with its shipment marks (`marked_head`), and a shipment
    applied during the build is an index advance as a moved head is. While a shipment is
    half applied the rows are not the head's alone: the result is not returned, and a
    retryable OverloadedError says why."""
    for _ in range(settings.code_map_render_attempts):
        at = (head, "") if head is not None else await _head(repo, org, ns, what, shipments)
        with degradations.scoped() as noted:
            value = await build(at[0])
            kept = degradations.keepable()
        # A completed index advance, not a snapshot of its progressive writes.
        if await _head(repo, org, ns, what, shipments) != at:
            head = None
            continue
        if not kept:
            degradations.restore(noted)
        return value, at[0], kept
    raise OverloadedError(f"Repository index changed while {what}; retry shortly.")


async def _head(repo: CodeRepo, org: str, ns: str, what: str, shipments: bool) -> tuple[str, str]:
    """(the indexed head, the shipment applied last when `shipments`, '' otherwise)."""
    if not shipments:
        return await repo.get_state(org, ns, "git_head"), ""
    at, mixed = await marked_head(repo, org, ns)
    if mixed:
        # An apply runs in passes 60 s apart, and the mark of one that failed stays until a
        # complete snapshot is applied.
        raise OverloadedError(
            f"A shipped index is half applied to the repository; retry {what} once the "
            "shipment is applied, or once a complete snapshot is shipped if it failed.",
            retry_after_s=60,
            reason="shipment_unfinished",
        )
    return at
