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
# The reader's target and org, the writer its own rows name, and the shadow's set it reads
# on them.
TARGET, ORG, WRITER, LABEL_SET = "n", "o", "me", 7


def own_reader(own: str) -> tuple[LabelScope, AbstractContextManager[None]]:
    """A reader of `TARGET` and of its shadow's `LABEL_SET` on the rows `WRITER` wrote, as
    `own` (one of `OWN_MODES`) reads them, and the per-item block its request reads in."""
    shadow = naming.shadow_of(TARGET)
    if own == "own_only":
        reader = LabelScope(
            targets=(TARGET,), org=ORG, own_only={shadow: frozenset({LABEL_SET})}, own_actor=WRITER
        )
        return reader, nullcontext()
    reader = LabelScope(
        targets=(TARGET,),
        org=ORG,
        shadows={shadow: (LABEL_SET,)},
        per_item={shadow: frozenset({LABEL_SET})},
        own_actor=WRITER,
    )
    return reader, per_item_scope.bound(PerItemScope(Items.NONE, Rows.OWN, own_actor=WRITER))
