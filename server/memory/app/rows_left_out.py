"""What a read of memories leaves out of the per-item rows its caller's check admits.

A request whose per-item scope serves its own rows (`include_per_item: "own"`) or none
(`false`) counts the per-item rows it leaves out that the caller's check admits
(`per_item_scope.note_left_out`), on a namespace whose label scope reads a set that
carries items under a scope serving every such row (`every_label`): the answer's entry is
decided by the sets the caller may read, never by the rows a read finds. A read of every
such row runs under that scope (`reading_every_row`, `per_item_scope.checking_rows`),
which marks no mirror read, and judges each row it reads by the request's rows mode
(`left_out`): `memory.list` at another time. Today's list counts its total under both
scopes (`note_total_left_out`).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager

from server.core import label_scope, per_item_scope
from server.core.error_summary import error_summary
from server.core.label_scope import LabelScope
from server.core.logging_config import log_value
from server.core.per_item_scope import PerItemScope, Rows
from server.memory.domain.labels import column

log = logging.getLogger(__name__)


async def every_label(org: str, namespace: str) -> LabelScope | None:
    """The label scope of `namespace` read under a scope serving every per-item row the
    caller's check admits (`reading_every_row`), when the request's scope counts what it
    leaves out and serves fewer of those rows, and the label scope reads a set that
    carries items; None when the listing has nothing to count."""
    scope = per_item_scope.current()
    if not scope.counts or scope.rows is Rows.ADMITTED:
        return None
    with per_item_scope.checking_rows():
        label = await label_scope.scope(org, [namespace])
    return label if label.per_item else None


@contextmanager
def reading_every_row() -> Iterator[None]:
    """Around a read of every per-item row the caller's check admits, its items checked
    under no collection limit (`per_item_scope.checking_rows`). A read that does not
    finish names no count (`per_item_scope.counting`)."""
    with per_item_scope.counting(), per_item_scope.checking_rows():
        yield


def left_out(row: object, label: LabelScope, scope: PerItemScope) -> bool:
    """Whether `scope`'s rows mode leaves out `row`, read under `reading_every_row` with
    `label` (`every_label`): a row of a set that carries items (`LabelScope.per_item`; a
    scope loaded under no collection limit holds no set read on the reader's own rows
    alone), which `none` never serves and `own` serves only where the caller wrote it, as
    `label_scope.admits` keeps rows under those modes."""
    if scope.rows is Rows.ADMITTED:
        return False
    namespace = str(column(row, "namespace") or "")
    set_id = int(column(row, "label_set_id") or 0)
    if set_id not in label.per_item.get(namespace, ()):
        return False
    mine = bool(scope.own_actor) and column(row, "actor") == scope.own_actor
    return scope.rows is Rows.NONE or not mine


async def note_total_left_out(
    org: str, namespace: str, served: int, every: Callable[[], Awaitable[int]]
) -> None:
    """For a listing of `namespace` with per-item rows to count (`every_label`), count
    them: `every()`, the listing's total read under `reading_every_row`, less `served`,
    the total it answers. A count that fails names no number, and the listing answers
    without it."""
    try:
        if await every_label(org, namespace) is None:
            return
        with reading_every_row():
            admitted = await every()
    except Exception as e:  # noqa: BLE001 — the list answers without its left-out count
        per_item_scope.note_left_out()
        per_item_scope.note_uncounted()
        log.warning(
            "left-out count of a list of %s failed: %s", log_value(namespace), error_summary(e)
        )
        return
    per_item_scope.note_left_out(rows=max(admitted - served, 0))
