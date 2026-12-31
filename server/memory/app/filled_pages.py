"""A page of a listing that leaves out some of the items it reads.

A read that leaves out items its caller may not be told of reads on past them until it
holds `limit` items or the listing ends (`filled`): a short page that says more follow
would count the items left out, and a cursor cut at one would name it. Its users are the
reads that serve only the items beside rows the caller reads (`memory.export_evidence`,
the link lists of `memory.backlinks` and `memory.provenance`), and `knowledge.list` with
`deleted_only`, which leaves out the documents removed for privacy.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from server.core.errors import BackendUnavailableError

# A page first reads `limit + 1` items. While the items it leaves out keep it short of
# `limit + 1` it serves, it reads on, twice as many each time up to `_READ_MAX`, and once it
# has read `_PAGE_SCAN_MAX` it refuses.
_READ_MAX = 4096  # not a setting: a scale bound on one read
_PAGE_SCAN_MAX = 50_000  # not a setting: a scale bound on one page's scan


async def filled[R, P](
    read: Callable[[P | None, int], Awaitable[list[R]]],
    serve: Callable[[list[R]], Awaitable[list[R]]],
    position: Callable[[R], P],
    after: P | None,
    limit: int,
    *,
    op: str,
) -> tuple[list[R], P | None]:
    """The first `limit` items `serve` keeps of a listing, read past `after` with
    `read(after, size)`, and the position of the last of them when another kept item
    follows, else None: the next page starts after an item served, never after one left
    out. Raises once `_PAGE_SCAN_MAX` items are read, naming `op`."""
    kept: list[R] = []
    size, scanned = limit + 1, 0
    while scanned < _PAGE_SCAN_MAX:
        rows = await read(after, size)
        if rows:
            kept += await serve(rows)
        if len(kept) > limit or len(rows) < size:
            page = kept[:limit]
            return page, (position(page[-1]) if len(kept) > limit else None)
        scanned += len(rows)
        after = position(rows[-1])
        size = min(2 * size, _READ_MAX)
    raise BackendUnavailableError(f"{op} read past its scan budget without filling the page")
