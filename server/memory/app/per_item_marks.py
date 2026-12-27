"""The mark a memory read's answer carries when it serves another principal's per-item rows.

A read of a mirror marks its answer `mirrored` (`request_work.mark_mirrored`), and a client
that holds session protection stops its automatic reads and saves in that session once an
answer carries it. A row of a derived shadow whose label carries items, or holds a
person's kept entry, holds content drawn from such documents: served to a principal that
did not write it, it marks the answer the same way (`label_scope.foreign_per_item`). A
principal's own kept or labelled rows mark nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import compress

from server.core import label_scope, naming, request_work
from server.memory.app.provenance import writer_actor
from server.memory.domain.labels import column


async def served[R](org: str, namespace: str, rows: Sequence[R]) -> list[R]:
    """`rows`, the rows a read of `namespace` serves, less those `serves` leaves out."""
    return list(compress(rows, await serves(org, namespace, rows)))


async def serves(org: str, namespace: str, rows: Sequence[object]) -> list[bool]:
    """Whether each of `rows`, the rows a read of `namespace` serves, is still served, once
    the answer is marked when one of them is another principal's per-item row. Outside a
    request there is no answer to mark, so those rows are left out."""
    if not any(naming.is_shadow(str(column(r, "namespace") or "")) for r in rows):
        return [True] * len(rows)
    scope = await label_scope.scope(org, [namespace])
    own = writer_actor()
    foreign = [label_scope.foreign_per_item(r, scope, own) for r in rows]
    if not any(foreign) or request_work.mark_mirrored():
        return [True] * len(rows)
    return [not f for f in foreign]
