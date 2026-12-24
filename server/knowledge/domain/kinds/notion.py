"""The `notion` kind's spec: its pages and database rows, located by page id. Pure: no
I/O. The client is `server.clients.notion` and the turns
`server.knowledge.app.source_sync_notion` and `source_sync_notion_workspace`.

A source with a `workspace` item reads every page and data-source row shared with its
integration, but those its exclusion items keep out, over a traversal that spans turns.
Its sync state keeps the traversal as ids, counts and times, never titles:

- `traversal`: the generation (one full reading of the workspace), its phase, the search
  step and cursor, and its counters (`Traversal`).
- `changes`: the reading of the edits since the source's stamp, which a turn's end leaves
  for the next turn to resume (`Changes`).
- `child_pages`: each page the source knows, `<holder>|<mark>`. The holder is the page
  or data source it sits in, '' for a root; the mark says what the generation did with
  it (`MARKS`), and a mark of an older generation says nothing of this one.
- `data_sources`: each data source the source knows, `<holder>|<generation>`, the
  generation that last queried it.
- `queue`: the work left in the generation. A page is `p:<holder>`, a database
  `db:<holder>`, a data source `ds:<holder>`, and a window of a data source's rows by
  creation time is keyed `<data source>@<from>` with `w:<before>`, then `|<n>` once its
  query failed n times. Page entries are bounded by NOTION_QUEUE_MAX; a page found past
  it waits in `child_pages` (`WAITING`).
- `checkpoint_at`: when the last turn that left work in the queue ended; '' with none left.

Every shared source also keeps its id pass under `unshare` (`UnsharePass`): ids, counts and
times. The pass runs every half of the source's unshare bound (`UNSHARE_BOUND`): it lists
the integration's page ids through the search, then looks up the stored pages the search
no longer returns, so a page unshared from the integration stops being served within the
bound. The search is documented incomplete: absence alone retires nothing. A page unshared
after a pass listed it is left to the next one, so the bound counts from the start of the
last pass to end. While a pass's listing spans turns, the stored pages it listed so far
wait in the `unshare_seen` map.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta
from math import ceil
from typing import TYPE_CHECKING, Any, Final, Literal

from server.core.datetimes import iso_utc_ms, parse_iso_aware
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    OptionSpec,
    by_item_id,
    capabilities,
    last_complete,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import ITEM_FIELDS, NOTION_UNSHARE_MIGRATION
from server.settings import settings

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

document_id = by_item_id("page_id")
synced_at = last_complete

# The bounds of the unshare bound, in seconds: 15 minutes to 7 days.
UNSHARE_BOUND_MIN_S: Final = 900  # not a setting: the option's wire bounds
UNSHARE_BOUND_MAX_S: Final = 604_800  # not a setting: the option's wire bounds


def _bound(value: Any) -> int:
    if type(value) is not int or not UNSHARE_BOUND_MIN_S <= value <= UNSHARE_BOUND_MAX_S:
        raise ValueError
    return value


# The longest a page unshared from the integration may still be served, in seconds: an id
# pass runs every half of it. Refused below the smallest bound the source can hold
# (`unshare_min_bound`).
UNSHARE_BOUND = OptionSpec(
    key="unshare_bound_s",
    default=21_600,
    parse=_bound,
    expects=f"a whole number of seconds, {UNSHARE_BOUND_MIN_S:,} to {UNSHARE_BOUND_MAX_S:,}",
    gate=NOTION_UNSHARE_MIGRATION,
)

SPEC = KindSpec(
    kind="notion",
    item_types=tuple(ITEM_FIELDS["notion"]),
    document_item_types=frozenset({""}),
    options=(AUTHOR_TAGS, UNSHARE_BOUND),
    author_tags_default=frozenset(),
    ceiling=Terms("allowed"),
    capabilities=capabilities(
        listing="P",
        list_changes="Y",
        removal_evidence="Y",
        complete_enumeration="N",
        document_permissions="N",
        identities="N",
        service_auth="Y",
        live_ops="Y",
        revisions="Y",
        subscriptions="Y",
    ),
    lag=KindLag(
        freshness_target_s=FRESHNESS_TARGET_S["notion"], deletion_s=26 * 3600, permissions_s=None
    ),
    facet_prefixes=FACET_PREFIXES,
    kind_tag_prefixes=(),
    document_id=document_id,
    synced_at=synced_at,
    authors_unkeyed=True,
)

# Page entries a workspace source's queue holds, at most.
NOTION_QUEUE_MAX: Final = 5_000  # not a setting: bounds the detail a turn writes
TRAVERSAL, CHANGES, QUEUE, DATA_SOURCES, CHECKPOINT, CHILD_PAGES = (
    "traversal",
    "changes",
    "queue",
    "data_sources",
    "checkpoint_at",
    "child_pages",
)
# The sync-state keys a source keeps only while it holds a workspace item.
WALK_KEYS: Final = (TRAVERSAL, CHANGES, QUEUE, DATA_SOURCES, CHECKPOINT)
# What a generation did with a page, as its mark's prefix before the generation number:
# read (written, unchanged or held back), kept out by an exclusion, kept unread because
# where it sits could not be told, found gone (not found or in the trash), unread (the
# store refused the read), found and waiting for a place in the queue, or put off by a
# failure that may pass, for each later turn to handle again.
HANDLED, EXCLUDED, KEPT, GONE, UNREAD, WAITING, RETRY = "", "-", "k", "x", "u", "p", "r"
MARKS: Final = (HANDLED, EXCLUDED, KEPT, GONE, UNREAD, WAITING, RETRY)
# The marks a generation is done with: the page is not handled again in it. A kept page is
# handled again when the generation reaches it anew: a parent read since may tell its place.
SETTLED: Final = frozenset({HANDLED, EXCLUDED, GONE, UNREAD})
# The marks whose stored copy a generation's end keeps without a lookup.
LISTED: Final = frozenset({HANDLED, KEPT, RETRY})
PHASES: Final = ("listing", "retiring", "done")
STEPS: Final = ("pages", "data_sources", "queue")
# The earliest creation time a data source's first window starts at.
WINDOW_FLOOR: Final = "2000-01-01T00:00:00.000Z"
# A window this narrow is not split again.
_NARROWEST: Final = timedelta(seconds=1)


def reads_workspace(items: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a source's items read everything shared with its integration."""
    return any(i.get("type") == "workspace" for i in items)


@dataclass(frozen=True)
class Exclusions:
    """The data sources and creators a workspace source keeps out, by dashed id."""

    data_sources: frozenset[str] = frozenset()
    creators: frozenset[str] = frozenset()

    @classmethod
    def of(cls, items: Sequence[Mapping[str, Any]]) -> Exclusions:
        def ids(item_type: str) -> frozenset[str]:
            return frozenset(str(i["id"]) for i in items if i.get("type") == item_type)

        return cls(ids("exclude_data_source"), ids("exclude_creator"))


def in_excluded_data_source(obj: Mapping[str, Any], ex: Exclusions) -> bool:
    """Whether an exclusion keeps out an object with its data source: an excluded data
    source, or a row or data source of one. An excluded id may also be a database's,
    stored unchecked past the ones an add or update checks (`source_probes.probe`); it keeps
    out the database, its data sources and their rows. The object's own `id`, `object`
    and `parent` tell, so a search's partial object answers too: it only keeps a page out."""
    if obj.get("object") in ("data_source", "database") and str(obj.get("id") or "") in (
        ex.data_sources
    ):
        return True
    parent = obj.get("parent")
    return isinstance(parent, Mapping) and any(
        str(parent.get(key) or "") in ex.data_sources for key in ("data_source_id", "database_id")
    )


def excluded(obj: Mapping[str, Any], ex: Exclusions) -> bool:
    """Whether an exclusion keeps out a page, data source or database read whole: an
    excluded data source and what it holds (`in_excluded_data_source`), or a page an
    excluded person or integration created."""
    if in_excluded_data_source(obj, ex):
        return True
    creator = obj.get("created_by")
    return isinstance(creator, Mapping) and str(creator.get("id") or "") in ex.creators


def split_window(start: str, end: str) -> str | None:
    """The middle of the creation-time window [`start`, `end`), where it splits in two;
    None when the window is a second or narrower, or either end is no time."""
    a, b = parse_iso_aware(start), parse_iso_aware(end)
    if a is None or b is None or b - a <= _NARROWEST:
        return None
    return iso_utc_ms(a + (b - a) / 2)


def entry(holder: str, mark: str = "") -> str:
    """A `child_pages` or `data_sources` value: the holder, then the mark."""
    return f"{holder}|{mark}"


def holder_of(value: Any) -> str:
    """The holder a stored value names; '' for a root or a value of no known form."""
    if not isinstance(value, str):
        return ""
    return value.rpartition("|")[0] if "|" in value else value


def mark_of(state: str, generation: int) -> str:
    """A page's mark: what `generation` did with it (`MARKS`)."""
    return f"{state}{generation}"


def state_in(value: Any, generation: int) -> str | None:
    """What `generation` did with the page a stored value is of (one of `MARKS`); None
    when the value holds no mark of that generation."""
    if not isinstance(value, str) or "|" not in value:
        return None
    mark = value.rpartition("|")[2]
    state = mark.rstrip("0123456789")
    number = mark[len(state) :]
    if state not in MARKS or not number or number != str(generation):
        return None
    return state


def generation_in(value: Any) -> int:
    """The generation a stored value's mark names; 0 for none."""
    if not isinstance(value, str) or "|" not in value:
        return 0
    digits = value.rpartition("|")[2].lstrip("".join(MARKS))
    return int(digits) if digits.isdigit() and len(digits) < 10 else 0


def _read[S: DataclassInstance](fresh: S, raw: Any) -> S:
    """A stored copy of `fresh`'s dataclass, each field `raw` lacks at `fresh`'s value;
    `fresh` itself when `raw` is no mapping or holds a field of another type."""
    if not isinstance(raw, Mapping):
        return fresh
    values = {f.name: raw.get(f.name, getattr(fresh, f.name)) for f in fields(fresh)}
    if any(type(v) is not type(getattr(fresh, k)) for k, v in values.items()):
        return fresh
    return replace(fresh, **values)


@dataclass
class Traversal:
    """Where a workspace source's reading stands. A generation lists every page the search,
    the traversal of known pages and the data-source queries find, then, in `retiring`,
    looks up each stored page it did not list."""

    generation: int = 0
    phase: str = "done"
    started_at: str = ""
    done_at: str = ""
    # The sync request the generation started for, so one request starts one generation.
    for_request: str = ""
    search_cursor: str = ""
    search_step: str = "pages"
    # A data-source window stayed incomplete at its narrowest or failed its every try, or a
    # map passed its bound: the generation retires nothing.
    incomplete: bool = False
    search_incomplete: int = 0
    partitioned_queries: int = 0
    # Pages kept out, and pages whose place could not be told: a page counts when its mark
    # becomes one, and a row the search shows in an excluded data source, which gets no
    # mark, each time it is listed, so again when an expired search cursor restarts the
    # listing.
    excluded: int = 0
    ancestry_unknown: int = 0

    @classmethod
    def of(cls, raw: Any) -> Traversal:
        """A stored traversal; a fresh one (no generation, done) when it is not one."""
        found = _read(cls(), raw)
        if found.phase not in PHASES or found.search_step not in STEPS or found.generation < 0:
            return cls()
        return found

    def state(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Changes:
    """Where a workspace source's reading of the edits since its stamp stands. A round
    reads the search from its newest edit back to `since`, less the settle margin; one a
    turn's end cuts keeps the search cursor it resumes at, the newest edit its first page
    listed, which becomes `since` once the round ends, and whether a search page of the
    round answered incomplete, which keeps `since` for the next round to list again. The
    source's own stamp moves only on a turn that ended whole; this one moves on every
    round's end."""

    since: str = ""
    cursor: str = ""
    newest: str = ""
    incomplete: bool = False

    @classmethod
    def of(cls, raw: Any) -> Changes:
        """Stored changes; fresh ones when they are not."""
        return _read(cls(), raw)

    def state(self) -> dict[str, Any]:
        return asdict(self)


def traversal_shown(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a reader sees of a workspace source's traversal: its generation, phase and
    counters, the entries its queue holds (at most NOTION_QUEUE_MAX pages, besides
    databases, data sources and windows) and when a turn last left work in it; None for a
    source that keeps none."""
    raw = state.get(TRAVERSAL)
    if not isinstance(raw, Mapping):
        return None
    trav = Traversal.of(raw)
    queue = state.get(QUEUE)
    checkpoint = state.get(CHECKPOINT)
    return {
        "generation": trav.generation,
        "phase": trav.phase,
        "started_at": trav.started_at,
        "done_at": trav.done_at,
        "queue": len(queue) if isinstance(queue, Mapping) else 0,
        "checkpoint_at": checkpoint if isinstance(checkpoint, str) else "",
        "incomplete": trav.incomplete,
        "search_incomplete": trav.search_incomplete,
        "partitioned_queries": trav.partitioned_queries,
        "excluded": trav.excluded,
        "ancestry_unknown": trav.ancestry_unknown,
    }


# What an id pass may spend: a share of the source's rate, the lookups it expects for the
# stored pages the search misses, and the ids one search request answers.
UNSHARE_SHARE: Final = 0.25  # not a setting: the rest of the rate is the content sync's
LOOKUP_ALLOWANCE: Final = 0.01  # not a setting: the share of stored pages a search misses
PAGE_IDS_PER_REQUEST: Final = 100  # not a setting: the store's search page size
# A pass looks up this many times the allowance at most; the rest of the stored pages the
# search missed wait for a later pass.
LOOKUP_HEADROOM: Final = 4  # not a setting: room for a burst of unshared pages
UNSHARE: Final = "unshare"
# The stored pages a pass's search listed, `{page id: 1}`, kept only while its listing
# spans turns: a map keyed by document (`sources.DOCUMENT_MAPS`).
UNSHARE_SEEN: Final = "unshare_seen"
UNSHARE_STEPS: Final = ("pages", "lookup", "done")


def unshare_requests(pages: int, listed: int) -> int:
    """The requests one id pass makes for a source that stores `pages` pages, whose
    integration's search listed `listed` page ids to the last pass: the search's pages of
    ids, as many as the larger of the two (the search returns every page the integration
    shares, not only those the source stores), and the lookups of the stored pages it is
    expected to miss."""
    listing = max(pages, listed)
    return ceil(listing / PAGE_IDS_PER_REQUEST) + ceil(pages * LOOKUP_ALLOWANCE)


def unshare_turn_gap_s() -> int:
    """The longest from the start of a source's sync turn to the end of its next one: the
    turn may start its sync pass, which runs `knowledge_source_sync_max_pass_seconds` at
    most, the next sync pass starts `knowledge_source_sync_interval_seconds` after that one
    ended, and the next turn may end it."""
    interval = settings.knowledge_source_sync_interval_seconds
    return interval + 2 * settings.knowledge_source_sync_max_pass_seconds


def _whole_minutes(seconds: float) -> int:
    """`seconds` rounded up to a minute, and UNSHARE_BOUND_MIN_S at least."""
    return max(UNSHARE_BOUND_MIN_S, ceil(seconds / 60) * 60)


def unshare_turn_floor_s() -> int:
    """The smallest unshare bound a source's sync turns hold, whatever it stores. A pass is
    due half a bound after the last one started and runs in the source's first turn from
    then, which may end `unshare_turn_gap_s` after the start of the turn before it: the
    turns hold no bound below twice the gap. Rounded up to a minute."""
    return _whole_minutes(2 * unshare_turn_gap_s())


def unshare_min_bound(pages: int, listed: int, rate_rps: float) -> int:
    """The smallest unshare bound a source holds that stores `pages` pages, whose last id
    pass listed `listed` page ids, at `rate_rps` requests a second: the turns' floor
    (`unshare_turn_floor_s`), or more when two passes a bound need more than UNSHARE_SHARE
    of the rate, so unshare_requests(pages, listed) * 2 / bound <= rate_rps *
    UNSHARE_SHARE. Rounded up to a minute."""
    budget = unshare_requests(pages, listed) * 2 / (rate_rps * UNSHARE_SHARE)
    return max(unshare_turn_floor_s(), _whole_minutes(budget))


def unshare_binds(smallest_s: int) -> Literal["turns", "rate"]:
    """What sets a smallest bound of `smallest_s` (`unshare_min_bound`): the sync turns'
    floor, or the rate budget once it needs more."""
    return "rate" if smallest_s > unshare_turn_floor_s() else "turns"


def lookup_cap(pages: int) -> int:
    """The stored pages one id pass looks up at most, of `pages`."""
    return ceil(pages * LOOKUP_ALLOWANCE * LOOKUP_HEADROOM)


@dataclass
class UnsharePass:
    """A source's id pass, as its sync state keeps it under UNSHARE. In `pages` it lists the
    integration's page ids through the search, from `cursor`; in `lookup` it looks up
    `missing`, the stored pages the search did not list; `done` waits until the next pass
    is due (`unshare_due`)."""

    step: str = "done"
    started_at: str = ""
    # When the last pass to end started and ended; '' before the first did. Every page
    # unshared before its start was retired by its end: one unshared after the pass listed
    # it is left to the next pass.
    covered_from: str = ""
    done_at: str = ""
    cursor: str = ""
    # The stored pages the search did not list that are still to be looked up.
    missing: list[str] = field(default_factory=list)
    # The last page a pass looks up: the next one starts after it, so pages the search
    # keeps missing do not hold back the ones after them.
    looked_up_to: str = ""
    # The page ids the search returned to the last complete listing: every page the
    # integration shares, which can be far more than the source stores, and each listing
    # pages through them all. `listing` counts those of the listing under way.
    listed: int = 0
    listing: int = 0
    # The source's stored pages, and the smallest bound it holds for them and its listing,
    # as its last turn counted them.
    pages: int = 0
    smallest_bound_s: int = 0
    # Stored pages the search missed past the lookups of the pass that listed last, left to
    # a later pass, those in `failing` apart.
    deferred: int = 0
    # Stored pages whose lookup failed, until a lookup or a listing decides them: a pass
    # asks them again after its other pages until the next pass is due, then leaves them to
    # a later one. Each maps to what the bound counted from when its lookup first failed
    # (`decided_since`), from which the bound counts for it.
    failing: dict[str, str] = field(default_factory=dict)
    # While pages wait, the passes look them up in rounds: a round starts after the page
    # `round_from` and ends in the pass whose lookups reach it again, which starts the next
    # round (`starts_round`, set when its listing ends). Each page was then looked up or
    # listed since `round_since`, the start of the round's first pass. '' with none waiting.
    round_from: str = ""
    round_since: str = ""
    starts_round: bool = False
    # While pages wait, what the bound is counted from: the `round_since` of the last round
    # to end, or before one has, the start of the pass before the first that left pages;
    # '' with none waiting.
    deferred_since: str = ""
    # Pages retired more than the bound after what it counts from for them, all passes
    # counted.
    missed: int = 0
    # When the source is past its bound (`since` plus the bound as the last turn read it);
    # '' before any pass.
    due_by: str = ""

    @classmethod
    def of(cls, raw: Any) -> UnsharePass:
        """A stored pass with its non-string ids dropped; a fresh pass when the value is not a
        mapping, a field has another type, or the step is unknown."""
        if isinstance(raw, Mapping):
            raw = {k: _ids(v) for k, v in raw.items()}
        found = _read(cls(), raw)
        return found if found.step in UNSHARE_STEPS else cls()

    def state(self) -> dict[str, Any]:
        """The pass as the sync state keeps it, an empty list or map of ids left out."""
        return {k: v for k, v in asdict(self).items() if v not in ([], {})}

    def since(self) -> datetime | None:
        """What the bound is counted from: the earliest of `decided_since` and the times of
        the pages whose lookup failed (`failing`)."""
        left = (parse_iso_aware(at) for at in self.failing.values())
        return min((at for at in (self.decided_since(), *left) if at is not None), default=None)

    def decided_since(self) -> datetime | None:
        """What the bound is counted from for every stored page but those in `failing`:
        `deferred_since` while pages a pass left wait, else the start of the last pass to
        end, else the first's start."""
        return (
            parse_iso_aware(self.deferred_since)
            or parse_iso_aware(self.covered_from)
            or parse_iso_aware(self.started_at)
        )


def _ids(value: Any) -> Any:
    """A stored list of ids, or map of ids to times, with its non-string entries dropped;
    any other value as it is."""
    if isinstance(value, list):
        return [i for i in value if isinstance(i, str)]
    if isinstance(value, Mapping):
        return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}
    return value


def unshare_due(p: UnsharePass, bound_s: int, now: datetime) -> bool:
    """Whether a turn at `now` goes on with the id pass: one is under way, none has ended,
    or half the bound has passed since the last one to end started."""
    began = parse_iso_aware(p.covered_from)
    return p.step != "done" or began is None or now >= began + timedelta(seconds=bound_s / 2)


def unshare_overdue_s(p: UnsharePass, bound_s: int, now: datetime) -> int:
    """How far past its bound a source is at `now`, in seconds; 0 inside it and before any
    pass."""
    since = p.since()
    return 0 if since is None else max(0, int((now - since).total_seconds()) - bound_s)


def unshare_shown(state: Mapping[str, Any], bound_s: int, now: datetime) -> dict[str, Any] | None:
    """What a reader sees of a source's id pass: the bound, when the last pass ended and how
    long ago (None before one did), the page ids its listing returned, the stored pages, the
    smallest bound the source holds for them and what sets it, the pages left to a later
    pass (past a pass's lookups, or after a failed lookup) and the retirements counted past
    the bound; None for a source with none."""
    raw = state.get(UNSHARE)
    if not isinstance(raw, Mapping):
        return None
    p = UnsharePass.of(raw)
    done = parse_iso_aware(p.done_at)
    return {
        "bound_s": bound_s,
        "last_pass_at": p.done_at,
        "pass_age_s": max(0, int((now - done).total_seconds())) if done else None,
        "listed": p.listed,
        "pages": p.pages,
        "smallest_bound_s": p.smallest_bound_s,
        "binds": unshare_binds(p.smallest_bound_s),
        "deferred": p.deferred + len(p.failing),
        "missed": p.missed,
    }


__all__ = [
    "CHANGES",
    "CHECKPOINT",
    "CHILD_PAGES",
    "DATA_SOURCES",
    "EXCLUDED",
    "GONE",
    "HANDLED",
    "KEPT",
    "LISTED",
    "LOOKUP_ALLOWANCE",
    "MARKS",
    "NOTION_QUEUE_MAX",
    "PAGE_IDS_PER_REQUEST",
    "QUEUE",
    "RETRY",
    "SETTLED",
    "SPEC",
    "TRAVERSAL",
    "UNREAD",
    "UNSHARE",
    "UNSHARE_BOUND",
    "UNSHARE_BOUND_MAX_S",
    "UNSHARE_BOUND_MIN_S",
    "UNSHARE_SEEN",
    "UNSHARE_SHARE",
    "WAITING",
    "WALK_KEYS",
    "WINDOW_FLOOR",
    "Changes",
    "Exclusions",
    "Traversal",
    "UnsharePass",
    "document_id",
    "entry",
    "excluded",
    "generation_in",
    "holder_of",
    "in_excluded_data_source",
    "lookup_cap",
    "mark_of",
    "reads_workspace",
    "split_window",
    "state_in",
    "synced_at",
    "traversal_shown",
    "unshare_binds",
    "unshare_due",
    "unshare_min_bound",
    "unshare_overdue_s",
    "unshare_requests",
    "unshare_shown",
    "unshare_turn_floor_s",
    "unshare_turn_gap_s",
]
