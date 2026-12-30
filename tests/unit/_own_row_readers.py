"""Readers of a shadow's set on their own rows alone, for the reads that render the label
condition for the table they read (`label_scope.key_sql`, `label_scope.where`)."""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext

from server.core import naming, per_item_scope
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, PerItemScope, Rows

# The two ways a reader reads a set on its own rows alone: a set every list admits, which
# the reader holds on its own rows (`own_only`), or a set that carries items under a
# request that serves its own per-item rows (`own`).
OWN_MODES = ("own_only", "per_item_under_own")


def own_reader(
    own: str, target: str = "n", *, org: str = "o", writer: str = "me", label_set: int = 7
) -> tuple[LabelScope, AbstractContextManager[None]]:
    """A reader of `target` and of its shadow's `label_set` on the rows `writer` wrote, as
    `own` (one of `OWN_MODES`) reads them, and the block its request reads in."""
    shadow = naming.shadow_of(target)
    if own == "own_only":
        reader = LabelScope(
            targets=(target,), org=org, own_only={shadow: frozenset({label_set})}, own_actor=writer
        )
        return reader, nullcontext()
    reader = LabelScope(
        targets=(target,),
        org=org,
        shadows={shadow: (label_set,)},
        per_item={shadow: frozenset({label_set})},
        own_actor=writer,
    )
    return reader, per_item_scope.bound(PerItemScope(Items.NONE, Rows.OWN, own_actor=writer))
