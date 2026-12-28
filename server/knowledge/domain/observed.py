"""Observed access: one central copy of a store whose API hides per-item sharing, each item
read only by the people whose own complete listing held it
(docs/architecture/document-sources.md, Observed access).

A presenter is a person who reads the source's collection, connected their own account
for the kind and presented it to the source by their own act, from a primary sign-in
session after the notice (`NOTICE`, `NOTICE_VERSION`). An item's reader list is the set of
presenters whose last complete listing within the source's bound held it. Pure: no I/O.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

# The migration that adds `loom.knowledge_source_presenters`: `knowledge.source.add`
# takes `access: observed` only once every live process runs it (`machines.fleet_at`),
# since an older build serves no `access` it does not write.
OBSERVED_MIGRATION: Final = 509

# What a person reads before presenting, and its version: a present request echoes the
# version it was shown, and one that names another is refused (`preview_changed`). A
# change of the text raises the version.
NOTICE_VERSION: Final = 2
NOTICE: Final = (
    "Loom lists and fetches the items your account can open in this source with your "
    "account, on the source's schedule, so the upstream's logs show these reads under your "
    "name. Loom stores one copy of each item, readable by you and by each other presenter "
    "whose own account can open it, and mines decisions from it where the source mines. "
    "An item no other presenter can open is stored only where you opt in, readable by you "
    "only. Your credential is used only for this source. Stop presenting at any time in "
    "Connected accounts."
)


class PresenterState(StrEnum):
    """A presenter row's `state`. `waiting`: presented, while the source's budget cannot
    list them at its cadence; `stopped`: they stopped, or a pass dropped them."""

    PRESENTING = "presenting"
    WAITING = "waiting"
    STOPPED = "stopped"


class FirstListingState(StrEnum):
    """A presenter row's `first_listing_state`: their first complete listing since they
    presented."""

    IN_PROGRESS = "in_progress"
    COMPLETE = "complete"
    FAILED = "failed"


# The states whose rows count toward a source's presenters: presenting or waiting. A
# stopped row, or one in a state this build does not know, counts toward none.
JOINED_STATES: Final = frozenset({PresenterState.PRESENTING, PresenterState.WAITING})


def joined(state: str) -> bool:
    """Whether a row in `state` counts toward the source's presenters (`JOINED_STATES`)."""
    return state in JOINED_STATES


__all__ = [
    "JOINED_STATES",
    "NOTICE",
    "NOTICE_VERSION",
    "OBSERVED_MIGRATION",
    "FirstListingState",
    "PresenterState",
    "joined",
]
