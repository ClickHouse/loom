"""Observed access: one central copy of a store whose API hides per-item sharing, each item
read only by the people whose own complete listing held it
(docs/architecture/document-sources.md, Observed access).

A presenter is a person who reads the source's collection, connected their own account
for the kind and presented it to the source by their own act, from a primary sign-in
session after the notice (`NOTICE`, `NOTICE_VERSION`). An item's reader list is the set of
presenters whose last complete listing within the source's bound held it, stored once per
distinct set (`presenter_set_id`). A kind lists through its `ListingAdapter`; what it
lists is held back unstored when only one presenter may open it and they did not opt in
(`held_back`), and how often a source can list its presenters follows from its rate
(`smallest_cadence_s`). Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from math import ceil
from typing import TYPE_CHECKING, Final, Protocol

from server.knowledge.domain import document_access
from server.knowledge.domain.kinds import ListedItem, NativeDocument
from server.knowledge.domain.kinds.base import SINGLE_PRESENTER_OFFER
from server.knowledge.domain.sources import KnowledgeSource

if TYPE_CHECKING:
    from server.core.upstream_budget import Declared  # the budget store's module: no I/O here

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


# The migration that adds the listing rows and the interned presenter sets: a pass runs,
# and writes them and the presenter rows' counts, only once every live process runs it
# (`instances.fleet_at_cached`), so no row of either names a person while a process whose
# erasure knows neither table could run one. No observed source exists before
# `OBSERVED_MIGRATION`'s fleet mark.
LISTING_MIGRATION: Final = 512
# The most seconds a presenter's last complete listing admits them after it started,
# whatever knowledge_source_acl_stale_seconds says: half the listing rows' TTL, a literal
# in LISTING_MIGRATION, so no listing a presenter is judged by expires.
LISTING_BOUND_MAX_S: Final = 604_800  # not a setting: the TTL cannot read one
# Characters of the SHA-256 hex digest a presenter set is named by.
SET_ID_CHARS: Final = 32


def presenter_set_id(members: Iterable[str]) -> str:
    """The id of the presenter set of `members`: the first SET_ID_CHARS hex characters of
    the SHA-256 of their sorted, distinct subjects as a JSON array, so one set has one id
    whatever order its members were listed in."""
    canonical = json.dumps(sorted(set(members)), separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:SET_ID_CHARS]


class Listed(Protocol):
    """What a presenter row says of its listing, as `fresh` reads it."""

    @property
    def state(self) -> str: ...

    @property
    def complete_pass(self) -> str: ...

    @property
    def last_complete_listing_at(self) -> datetime: ...


def fresh(presenter: Listed, bound_s: int, now: datetime) -> bool:
    """Whether `presenter` admits: presenting, with a complete listing that started within
    `bound_s` of `now`, read as LISTING_BOUND_MAX_S at most, and not on a future clock. A
    listing that failed since leaves the last complete one standing until it ages past
    the bound."""
    return (
        presenter.state == PresenterState.PRESENTING
        and bool(presenter.complete_pass)
        and document_access.fresh(
            presenter.last_complete_listing_at, now, min(bound_s, LISTING_BOUND_MAX_S)
        )
    )


@dataclass(frozen=True, slots=True)
class FetchFailure:
    """A failed fetch through a presenter's account, as its kind reads the error: the
    item's `reason`; given up on its revision until it changes (`final`), else waiting a
    pass; `account_done` when every later request through that account would meet the
    same answer (a rate limit, a refused credential), so the pass sends it none; and the
    client's own message (`error`)."""

    reason: str
    final: bool = False
    account_done: bool = False
    error: str = ""


@dataclass(frozen=True, slots=True)
class Fetched:
    """An item read through a presenter's account: its document as the kind's sync
    composes it, and what that composition left out of it, by type (`left_out`), which
    the pass records on the copy and in the turn's `skipped_blocks`, as the kind's sync
    does."""

    doc: NativeDocument
    left_out: Mapping[str, int] = field(default_factory=dict)


class ListingAdapter[C](Protocol):
    """How observed access lists a kind under one presenter's own account `C`: every item
    it opens (`list_for`), whether it opens one now (`lookup`), whether the kind reports an
    item private to one person (`private_to_one`; None: it cannot tell), the item as the
    kind's sync composes it and what that left out (`fetch`), how a fetch's error reads
    (`failure_of`; None for one the kind does not know, which waits as a failed fetch),
    whether a stored copy at the listed revision is read again all the same (`refetch`,
    as the kind's sync judges it: one read too soon after a stamp coarser than the
    upstream's edits), and the upstream id an address names (`item_id`, the id a stored
    copy keeps; None for an address of no item).
    `complete_enumeration`: a complete listing names every item the account opens, so an
    item's absence from it is evidence; otherwise only a lookup that answers False is.
    `page_size`: the items one listing request returns. `documented`: the store's
    published rate, the one a presenter's credential lists at where the source declares
    none."""

    @property
    def complete_enumeration(self) -> bool: ...

    @property
    def page_size(self) -> int: ...

    @property
    def documented(self) -> Declared: ...

    def list_for(self, presenter_conn: C) -> AsyncIterator[ListedItem]: ...

    async def lookup(self, presenter_conn: C, address: str) -> bool: ...

    def private_to_one(self, item: ListedItem) -> bool | None: ...

    async def fetch(self, presenter_conn: C, address: str) -> Fetched: ...

    def failure_of(self, error: Exception) -> FetchFailure | None: ...

    def refetch(self, prior: Mapping[str, str], revision: str) -> bool: ...

    def item_id(self, address: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class ListedAddress:
    """One address the source's current listings hold: the presenters whose listing holds
    it, sorted, and their set's id (`presenter_set_id`), its latest edit any of them
    listed (None when none gave one), and the presenter who listed it first, through whom
    a new revision is fetched."""

    address: str
    presenters: tuple[str, ...]
    set_id: str
    edited_at: datetime | None
    first: str


def single_presenter_offered(src: KnowledgeSource) -> bool:
    """Whether the observed `src` offers its presenters the opt-in to storing the items
    only they open (its kind's `single_presenter_offer`, offered unless set false): while
    it does not, such an item is held back whatever a presenter chose."""
    return src.kind_options.get(SINGLE_PRESENTER_OFFER.key) is not False


def held_back(
    presenters: Sequence[str], private: bool | None, opted_in: Callable[[str], bool]
) -> bool:
    """Whether an item `presenters` list is held back unstored: one the kind reports
    private to one person (`private` True), or, where it cannot tell (None), one a single
    presenter lists, unless every presenter listing it opted in to storing the items only
    they can open."""
    alone = len(presenters) == 1 if private is None else private
    return alone and not all(opted_in(p) for p in presenters)


# The share of a presenter's own credential budget one listing a cadence may spend: the
# rest serves the fetches through it and the person's own sources on the same account.
LISTING_RATE_SHARE: Final = 0.5  # not a setting: the split of a budget the admin declares
# Presenters one pass lists at once.
LISTINGS_AT_ONCE: Final = 4  # not a setting: bounds the requests one source has in flight
# The share of what is left of a pass's mirrored phase at an observed source's turn that
# its listings and standings reads start in: the rest is storing what they listed, whose
# fetches and retirements stop at the phase's end.
LISTING_PHASE_SHARE: Final = 0.5  # not a setting: the split of a turn the rate check counts on
_DAY_S: Final = 86_400  # not a setting: the seconds in a day


def listing_requests(items: int, page_size: int) -> int:
    """The requests a listing of `items` items takes at `page_size` a request, as a source
    no presenter has listed yet is estimated: one at least, an empty listing's."""
    return max(1, ceil(max(items, 0) / max(page_size, 1)))


def smallest_cadence_s(
    *, presenters: int, requests: int, rate_rps: float, floor_s: int, share: float
) -> int:
    """The smallest cadence, in whole minutes and `floor_s` at least, at which a source can
    list `presenters` presenters each taking `requests` requests a listing, at `rate_rps`
    requests a second on each presenter's own credential: each listing within
    LISTING_RATE_SHARE of its credential's rate, and every listing, LISTINGS_AT_ONCE at a
    time, within the `share` of one cadence (above 0, 1 at most) that listings start in."""
    requests = max(requests, 1)
    own = requests / (rate_rps * LISTING_RATE_SHARE)
    every = max(presenters, 0) * requests / (rate_rps * LISTINGS_AT_ONCE * share)
    # To the millisecond first, so a share's rounding error never adds a minute.
    return max(floor_s, ceil(round(max(own, every), 3) / 60) * 60)


def requests_per_day(*, presenters: int, requests: int, cadence_s: int) -> int:
    """The listing requests a day `presenters` presenters each taking `requests` requests a
    listing send at `cadence_s`."""
    return ceil(max(presenters, 0) * max(requests, 1) * _DAY_S / max(cadence_s, 1))


def admitted(
    *,
    presenting: int,
    waiting: int,
    cadence_s: int,
    requests: int,
    rate_rps: float,
    floor_s: int,
    share: float,
) -> int:
    """How many of `waiting` presenters, in the order they presented, the source can list
    at `cadence_s` beside the `presenting` ones, each taking `requests` requests a listing
    in the `share` of each cadence listings start in: the most whose total still fits
    (`smallest_cadence_s`)."""
    fits = 0
    for n in range(1, max(waiting, 0) + 1):
        need = smallest_cadence_s(
            presenters=presenting + n,
            requests=requests,
            rate_rps=rate_rps,
            floor_s=floor_s,
            share=share,
        )
        if need > cadence_s:
            break
        fits = n
    return fits


__all__ = [
    "JOINED_STATES",
    "LISTINGS_AT_ONCE",
    "LISTING_BOUND_MAX_S",
    "LISTING_MIGRATION",
    "LISTING_PHASE_SHARE",
    "LISTING_RATE_SHARE",
    "NOTICE",
    "NOTICE_VERSION",
    "OBSERVED_MIGRATION",
    "SET_ID_CHARS",
    "FetchFailure",
    "Fetched",
    "FirstListingState",
    "Listed",
    "ListedAddress",
    "ListingAdapter",
    "PresenterState",
    "admitted",
    "fresh",
    "held_back",
    "joined",
    "listing_requests",
    "presenter_set_id",
    "requests_per_day",
    "single_presenter_offered",
    "smallest_cadence_s",
]
