"""Observed access: one central copy of a store whose API hides per-item sharing, each item
read only by the people whose own complete listing held it
(docs/architecture/document-sources.md, Observed access).

A presenter is a person who reads the source's collection, connected their own account
for the kind and presented it to the source by their own act, from a primary sign-in
session after the notice (`NOTICE`, `NOTICE_VERSION`). An item's reader list is the set of
presenters whose last complete listing within the source's bound held it
(`presenter_set_id` names that set, `fresh` judges one presenter). Pure: no I/O.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

# The migration that adds `loom.knowledge_source_presenters`: `knowledge.source.add`
# takes `access: observed` only once every live process runs it (`machines.fleet_at`),
# since an older build serves no `access` it does not write.
OBSERVED_MIGRATION: Final = 507

# What a person reads before presenting, and its version: a present request echoes the
# version it was shown, and one that names another is refused (`preview_changed`). A
# change of the text raises the version.
NOTICE_VERSION: Final = 1
NOTICE: Final = (
    "Loom lists and fetches the items your account can open in this source with your "
    "account, on the source's schedule, so the upstream's logs show these reads under your "
    "name. Loom stores one copy of each item, readable by you and by each other presenter "
    "whose own account can open it, and mines decisions from it where the source mines. "
    "An item only you can open is stored only where you opt in, readable by you only. "
    "Your credential is used only for this source. Stop presenting at any time in "
    "Connected accounts."
)

# How many hex characters of the SHA-256 of a sorted member list name a presenter set.
SET_ID_HEX: Final = 32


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


@dataclass(frozen=True, slots=True)
class Presenter:
    """What a freshness judgement reads of a presenter row."""

    state: str
    last_complete_listing_at: datetime | None
    listing_failed_at: datetime | None = None


def joined(state: str) -> bool:
    """Whether a row in `state` counts toward the source's presenters: one presenting or
    waiting; a stopped row, or one this build does not know, counts toward none."""
    return state in (PresenterState.PRESENTING, PresenterState.WAITING)


def presenter_set_id(members: Iterable[str]) -> str:
    """The id of the set of person subjects `members`: the first `SET_ID_HEX` hex
    characters of the SHA-256 of the sorted list without repeats, one per line, so the
    same people always name the same set."""
    text = "\n".join(sorted(set(members)))
    return hashlib.sha256(text.encode()).hexdigest()[:SET_ID_HEX]


def fresh(presenter: Presenter, bound: timedelta, now: datetime) -> bool:
    """Whether `presenter` admits anything now: presenting, with a complete listing no
    older than `bound` and no failed listing since. A presenter waiting, stopped, never
    listed, or whose last listing failed admits nothing until their next complete
    listing."""
    if presenter.state != PresenterState.PRESENTING:
        return False
    done = presenter.last_complete_listing_at
    if done is None or now - done > bound:
        return False
    failed = presenter.listing_failed_at
    return failed is None or failed < done


__all__ = [
    "NOTICE",
    "NOTICE_VERSION",
    "OBSERVED_MIGRATION",
    "SET_ID_HEX",
    "FirstListingState",
    "Presenter",
    "PresenterState",
    "fresh",
    "joined",
    "presenter_set_id",
]
