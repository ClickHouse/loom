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

A page's copy is its properties, then its blocks as Markdown (`page_document`). Its status
or first select is its `state:` tag, each select and multi-select option a
`prop-<property>:<option>` tag, and each rich-text property a leading `<Property>: <text>`
line. Its turn map names who wrote each passage: a block's creator, with one turn per run
of consecutive blocks one person or integration created (`page_turn_map`), so a person's
erasure removes their blocks whole and keeps everyone else's.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence, Set
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta
from math import ceil
from typing import TYPE_CHECKING, Any, Final, Literal

from server.core.datetimes import iso_utc_ms, parse_iso_aware
from server.core.hashing import sha256_text
from server.core.invisible_chars import strip_invisible
from server.core.naming import slugify
from server.knowledge.domain import native_proof
from server.knowledge.domain.catalog_card import (
    RESERVED_PREFIX_START,
    TAG_PREFIX_MAX,
    TAG_VALUE_MAX,
)
from server.knowledge.domain.convert import MEETING_NOTES, BlockSpan, inner_blocks, plain_text
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    LISTING_CADENCE,
    SINGLE_PRESENTER_OFFER,
    AuthorKind,
    Exposure,
    ExposureRoot,
    KindLag,
    KindSpec,
    NativeDocument,
    OptionSpec,
    PathOffer,
    by_item_id,
    capabilities,
    exposure_of,
    last_complete,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import (
    ITEM_FIELDS,
    NOTION_UNSHARE_MIGRATION,
    KnowledgeSource,
    item_ids,
    page_store_id,
)
from server.knowledge.domain.speaker_text import paragraph_turn_map
from server.settings import settings

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

document_id = by_item_id("page_id")
synced_at = last_complete
# A page's own tags: its state, and each select's and multi-select's options by property,
# under the reserved start no admin sets a tag with.
STATE_TAG, PROPERTY_TAG = "state:", RESERVED_PREFIX_START

# The bounds of the unshare bound, in seconds: 15 minutes to 7 days.
UNSHARE_BOUND_MIN_S: Final = 900  # not a setting: the option's wire bounds
UNSHARE_BOUND_MAX_S: Final = 604_800  # not a setting: the option's wire bounds


def _bound(value: Any) -> int:
    if type(value) is not int or not UNSHARE_BOUND_MIN_S <= value <= UNSHARE_BOUND_MAX_S:
        raise ValueError
    return value


# The longest a page unshared from the integration may still be served, in seconds: an id
# pass runs every half of it. Refused below the smallest bound the source can hold
# (`unshare_min_bound`), or, for a caller its page counts are withheld from, below the sync
# turns' floor alone (`unshare_turn_floor_s`), so such a caller can set one its pages miss.
UNSHARE_BOUND = OptionSpec(
    key="unshare_bound_s",
    default=21_600,
    parse=_bound,
    expects=f"a whole number of seconds, {UNSHARE_BOUND_MIN_S:,} to {UNSHARE_BOUND_MAX_S:,}",
    gate=NOTION_UNSHARE_MIGRATION,
)


def permission_paths(src: KnowledgeSource, *, mirrors_on: bool) -> tuple[PathOffer, ...]:
    """The permission paths a `notion` source is offered. A person's own (connected) source
    is read by its owner alone and takes none. A shared one is read collection-wide once a
    person acknowledges what it exposes, since the store reports no page's sharing to the
    integration, so per item is never offered; and observed, through the people who
    present their own accounts, once the kind's committed live verdict proves person
    listing (`native_proof.NATIVE_PERSON_LISTING`, never `NATIVE_PROVEN`) and per-item
    paths are on (`mirrors_on`)."""
    if src.credential_mode != "shared":
        return ()
    collection = PathOffer("namespace", needs_ack=True)
    verdict = native_proof.NATIVE_PERSON_LISTING.get("notion")
    if not (mirrors_on and verdict is not None and verdict.proven):
        return (collection,)
    # Observed access needs each person's own account to list what that person opens.
    return collection, PathOffer("observed", needs_ack=False, word="person_listing")


SPEC = KindSpec(
    kind="notion",
    item_types=tuple(ITEM_FIELDS["notion"]),
    # '' for a copy written before pages carried a turn map.
    document_item_types=frozenset({"", "other_document", "meeting_transcript"}),
    options=(AUTHOR_TAGS, UNSHARE_BOUND, LISTING_CADENCE, SINGLE_PRESENTER_OFFER),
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
    kind_tag_prefixes=(STATE_TAG, PROPERTY_TAG),
    document_id=document_id,
    synced_at=synced_at,
    # Each block's turn is keyed `uid:notion:<user id>` by the person who created it, an
    # id written as a page's is, and names no speaker: the API names a block's creator by
    # id alone.
    author_id_form="notion:<user id>",
    author_id_of=page_store_id,
    names_authors=False,
    permission_paths=permission_paths,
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


def _creator(obj: Mapping[str, Any]) -> str:
    """The id of the person or integration that created an object; '' when it names none."""
    creator = obj.get("created_by")
    return str(creator.get("id") or "") if isinstance(creator, Mapping) else ""


def excluded(obj: Mapping[str, Any], ex: Exclusions) -> bool:
    """Whether an exclusion keeps out a page, data source or database read whole: an
    excluded data source and what it holds (`in_excluded_data_source`), or a page, data
    source or database an excluded person or integration created."""
    return in_excluded_data_source(obj, ex) or _creator(obj) in ex.creators


def creator_rule(obj: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> str:
    """The rule id under which the source's `items` keep out an object by its creator:
    `creator:<index>`, the index of the first `exclude_creator` item that names it, never
    the creator's id; '' when none does."""
    creator = _creator(obj)
    return next(
        (
            f"creator:{n}"
            for n, item in enumerate(items)
            if creator and item.get("type") == "exclude_creator" and item.get("id") == creator
        ),
        "",
    )


def is_gone(obj: Mapping[str, Any] | None) -> bool:
    """Whether the store no longer has an object read (None), or has it in the trash or
    archived."""
    return obj is None or bool(obj.get("in_trash") or obj.get("archived"))


def parent_of(parent: Any) -> tuple[str, str]:
    """What a `parent` names: (workspace, ''), (page | data_source | database | block,
    id), or ('', '') for a form not read here."""
    if not isinstance(parent, Mapping):
        return "", ""
    found = str(parent.get("type") or "")
    if found == "workspace":
        return "workspace", ""
    for name in ("page", "data_source", "database", "block"):
        if found == f"{name}_id":
            return name, str(parent.get(found) or "")
    return "", ""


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


def stored_map(raw: Any) -> dict[str, str]:
    """A stored map of ids, its entries of any other form left out."""
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str)}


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


# The marks of a page that is not exposed: found gone, or one the store refused to read.
_NOT_EXPOSED: Final = frozenset({GONE, UNREAD})


def _tops(holders: Mapping[str, str], excluded: Set[str]) -> dict[str, str | None]:
    """Each id of `holders` (id -> the id it sits in, '' at the workspace's top) with the
    root its chain of holders reaches: itself for a root; '' when the chain leaves
    `holders` or loops; None when it passes an id of `excluded`. Each id is walked once."""
    top: dict[str, str | None] = dict.fromkeys(excluded)
    for start in holders:
        chain: list[str] = []
        walked: set[str] = set()
        node = start
        while node not in top:
            if node not in holders or node in walked:
                found: str | None = ""
                break
            chain.append(node)
            walked.add(node)
            if not (holder := holders[node]):
                found = node
                break
            node = holder
        else:
            found = top[node]
        top.update(dict.fromkeys(chain, found))
    return top


def exposure_tree(
    pages: Mapping[str, str],
    data_sources: Mapping[str, str],
    *,
    complete: bool,
    excluded: Set[str] = frozenset(),
) -> Exposure:
    """What a workspace source exposes, from where each page and data source sits (id ->
    the page or data source holding it, '' at the workspace's top): the objects at the top
    are its roots, and each page under one, at any depth, counts under it. A page whose
    chain of holders leaves what was read, or loops, counts under none (`other`); one
    under an id of `excluded`, which the source does not read, counts nowhere. Only a
    `complete` reading knows every root. The roots are untitled (`Exposure.titled`)."""
    top = _tops({**data_sources, **pages}, excluded)
    under = Counter(top[p] for p, held_by in pages.items() if held_by and top[p] is not None)
    roots = [
        ExposureRoot(i, "", "page", under[i])
        for i, held_by in pages.items()
        if not held_by and top[i] == i
    ]
    roots += [
        ExposureRoot(i, "", "data_source", under[i])
        for i, held_by in data_sources.items()
        if not held_by and top[i] == i
    ]
    counted = sum(1 for p in pages if top[p] is not None)
    return exposure_of(
        roots, other=under[""], counted=counted, complete=complete, every_root=complete
    )


def exposure_from_state(state: Mapping[str, Any]) -> Exposure:
    """A workspace source's exposure as its sync state tells it (`exposure_tree`): the
    pages its reading knows (`child_pages`) but those found gone or unread, the pages an
    exclusion keeps out and what sits under them left out, and its data sources. Complete
    while the latest reading of the whole workspace (`Traversal`) has ended with nothing
    left out: once another starts, the exposure is incomplete until that one ends."""
    pages: dict[str, str] = {}
    excluded: set[str] = set()
    for page_id, value in stored_map(state.get(CHILD_PAGES)).items():
        mark = state_in(value, generation_in(value))
        if mark == EXCLUDED:
            excluded.add(page_id)
        elif mark not in _NOT_EXPOSED:
            pages[page_id] = holder_of(value)
    data_sources = {k: holder_of(v) for k, v in stored_map(state.get(DATA_SOURCES)).items()}
    trav = Traversal.of(state.get(TRAVERSAL))
    whole = trav.generation > 0 and trav.phase == "done" and not trav.incomplete
    return exposure_tree(pages, data_sources, complete=whole, excluded=excluded)


def items_exposure(items: list[dict[str, Any]]) -> Exposure:
    """What a source that names its pages and databases exposes: each of them, every root
    it has, with what it holds uncounted."""
    roots = [ExposureRoot(i, "", "page", None) for i in item_ids(items, "page")]
    roots += [ExposureRoot(i, "", "database", None) for i in item_ids(items, "database")]
    return exposure_of(roots, other=0, counted=0, complete=False, every_root=True)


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
    is due (`unshare_due`). The rules it keeps: `app.source_sync_notion_unshare`."""

    step: str = "done"
    started_at: str = ""
    # When the last pass to end started and ended; '' before the first did.
    covered_from: str = ""
    done_at: str = ""
    cursor: str = ""
    # The stored pages the search did not list that are still to be looked up.
    missing: list[str] = field(default_factory=list)
    # The last page a pass looks up: the next one starts after it.
    looked_up_to: str = ""
    # The page ids the search returned to the last complete listing, and to the one under
    # way: every page the integration shares, which can be far more than the source stores.
    listed: int = 0
    listing: int = 0
    # The source's stored pages, and the smallest bound it holds for them and its listing,
    # as its last turn counted them.
    pages: int = 0
    smallest_bound_s: int = 0
    # Stored pages past the lookup cap of the pass that listed last, `failing` apart.
    deferred: int = 0
    # Stored pages whose lookup failed, each to what the bound counts from for it.
    failing: dict[str, str] = field(default_factory=dict)
    # The round of lookups under way: it started after `round_from`, in the pass that
    # started at `round_since`; `starts_round` marks the pass that ends it. '' with none.
    round_from: str = ""
    round_since: str = ""
    starts_round: bool = False
    # While pages wait, what the bound counts from; '' with none waiting.
    deferred_since: str = ""
    # Pages retired past the bound, all passes counted.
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
    """What a reader sees of a source's id pass (`KnowledgeSourceUnshare`); None for a
    source with none."""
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


# A page's properties: the tags they give it and the lines they lead its text with, at
# most (those past them are dropped and counted), and the text one line keeps.
MAX_PROPERTY_TAGS: Final = 20  # not a setting: a bound on one page's facet tags
MAX_LEAD_LINES: Final = 20  # not a setting: a bound on one page's leading lines
MAX_LEAD_CHARS: Final = 1_000  # not a setting: a bound on one rich-text property's line
# A property's slug in its tag prefix: what a tag's prefix holds after `prop-`.
_SLUG_MAX: Final = TAG_PREFIX_MAX - len(PROPERTY_TAG)
# What a property value's tag never holds: each run of these is one `-`.
_VALUE_BREAKS = re.compile(r"[\s,\x00-\x1f\x7f-\x9f]+")


@dataclass(frozen=True, slots=True)
class PageFacets:
    """What a page's properties give its copy."""

    tags: tuple[str, ...]  # `state:<value>` first, then each `prop-<slug>:<value>` in order
    lead: tuple[str, ...]  # `<Property>: <text>`, one line per rich-text property
    dropped: Mapping[str, int]  # tags_over_limit, lead_over_limit, value_empty


def _slug(name: str) -> str:
    """A property name as a tag prefix's: its ASCII letters and digits, else a hash of it."""
    return slugify(name, max_len=_SLUG_MAX) or "p" + sha256_text(name)[:8]


def _value(raw: str) -> str:
    """A property value as a tag value: lower case, each run of spaces, commas and
    control characters one `-`, characters that render as nothing dropped, cut to a tag
    value's length; '' for none left."""
    return _VALUE_BREAKS.sub("-", strip_invisible(raw).lower()).strip("-")[:TAG_VALUE_MAX]


def _option(raw: Any) -> str | None:
    """A status's, select's or option's name; None for an unset one."""
    name = raw.get("name") if isinstance(raw, Mapping) else None
    return name if isinstance(name, str) else None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def page_facets(properties: Mapping[str, Any]) -> PageFacets:
    """The tags and leading lines of a page's properties (a page object's or a data-source
    row's), in property name order. Its state is the first status property with a value,
    else the first select with one (`state:<value>`); each select value and multi-select
    option is `prop-<slug>:<value>`, and each rich-text property with text a leading line.
    A title is the document's title, and any other type (a number, a date, a person, a
    relation) gives nothing. The type decides, never the name, and only these two reserved
    prefixes are written, so no property sets a tag of an admin's taxonomy."""
    status = select = ""
    tags: dict[str, None] = {}
    lead: list[str] = []
    dropped: Counter[str] = Counter()

    def add(raw: str | None) -> str:
        value = _value(raw) if raw is not None else ""
        if raw is not None and not value:
            dropped["value_empty"] += 1
        return value

    named = [(str(k), v) for k, v in properties.items() if isinstance(v, Mapping)]
    for name, prop in sorted(named, key=lambda kv: (kv[0].casefold(), str(kv[1].get("id")))):
        kind = prop.get("type")
        if kind == "status":
            status = status or add(_option(prop.get("status")))
        elif kind == "select":
            if value := add(_option(prop.get("select"))):
                select = select or value
                tags[f"{PROPERTY_TAG}{_slug(name)}:{value}"] = None
        elif kind == "multi_select":
            options = prop.get("multi_select")
            for raw in options if isinstance(options, list) else ():
                if value := add(_option(raw)):
                    tags[f"{PROPERTY_TAG}{_slug(name)}:{value}"] = None
        elif kind == "rich_text":
            text = _one_line(plain_text(prop.get("rich_text")))[:MAX_LEAD_CHARS]
            if text:
                lead.append(f"{_one_line(name)}: {text}")
    state = status or select
    found = ([f"{STATE_TAG}{state}"] if state else []) + list(tags)
    dropped["tags_over_limit"] = max(0, len(found) - MAX_PROPERTY_TAGS)
    dropped["lead_over_limit"] = max(0, len(lead) - MAX_LEAD_LINES)
    return PageFacets(
        tuple(found[:MAX_PROPERTY_TAGS]), tuple(lead[:MAX_LEAD_LINES]), dict(+dropped)
    )


def _meetings(blocks: Sequence[Any]) -> Iterator[Mapping[str, Any]]:
    """The meeting blocks among `blocks` and the blocks they hold, in order."""
    for block in blocks:
        if isinstance(block, Mapping):
            if block.get("type") == MEETING_NOTES:
                yield block
            yield from _meetings(inner_blocks(block))


def _meeting_time(meeting: Mapping[str, Any]) -> datetime | None:
    """When a meeting block's meeting started: its calendar event's start, else its
    recording's."""
    body = meeting.get(MEETING_NOTES)
    held = body if isinstance(body, Mapping) else {}
    for key in ("calendar_event", "recording"):
        found = held.get(key)
        if isinstance(found, Mapping) and (at := parse_iso_aware(found.get("start_time"))):
            return at
    return None


def _turn(speaker: str, *, ref: int, kind: AuthorKind | Literal[""], start: int, end: int) -> Turn:
    """A turn over the characters [`start`, `end`), with no time, numbered later
    (`_numbered`)."""
    return Turn(
        turn_id=0,
        speaker=speaker,
        speaker_ref=ref,
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=None,
        char_start=start,
        char_end=end,
        permalink="",
        asr_confidence=None,
        author_kind=kind,
    )


@dataclass(slots=True)
class _Person:
    """A participant of a page's map while its blocks are read: the first name and kind
    the store gives for the user id, and whether they last edited a block another id
    created."""

    store_id: str
    name: str = ""
    bot: bool = False
    edits: bool = False


def _numbered(turns: Sequence[Turn], people: Sequence[Participant]) -> tuple[Turn, ...]:
    """`turns` numbered in order, a block run's named by its creator: their name as the
    store gives it ('' when it gives none) and whether a person or an integration wrote it."""
    out = []
    for n, t in enumerate(turns, start=1):
        if t.speaker_ref >= 0:
            who = people[t.speaker_ref]
            t = replace(t, speaker=who.name, author_kind="bot" if who.non_human else "person")
        out.append(replace(t, turn_id=n))
    return tuple(out)


def _section_turns(text: str, span: BlockSpan, start: int) -> list[Turn]:
    """A meeting block's summary as one turn of the platform's assistant, which wrote it;
    or its transcript's `<speaker>: <text>` paragraphs, each a turn of the speaker named,
    [] when none is labelled. `start`: where the section's text starts in `text`."""
    end = start + span.char_end - span.char_start
    if span.section == "summary":
        return [_turn("Summary", ref=-1, kind="agent", start=start, end=end)]
    found = paragraph_turn_map(text[start:end])
    return [
        _turn(t.speaker, ref=-1, kind="person", start=start + t.char_start, end=start + t.char_end)
        for t in (found.turns if found is not None else ())
    ]


def page_turn_map(
    blocks: Sequence[Any],
    spans: Sequence[BlockSpan],
    text: str,
    *,
    offset: int,
    creator: Mapping[str, Any],
    topic: str,
) -> tuple[TurnMap, dict[str, int]]:
    """The turn map of a page whose blocks wrote `text` from `offset` on (`spans`, as
    `convert.page_markdown_spans` gives them; the leading property lines are no block's).
    One turn per run of consecutive blocks one user created (`created_by`), a block's turn
    holding its own text and never its children's, so removing a creator's turns removes
    each of their blocks whole and leaves every other block as written; a block naming no
    creator is a turn of its own, of no participant. A meeting block's summary is one turn
    of the platform's assistant and its transcript's labelled paragraphs one turn each of
    the speaker named. The participants are the page's creator (`creator`) and every
    block's creator and last editor, once each by user id (`store_kind` `notion`, no
    email); one who last edited a block another id created is marked `edits_unattributed`,
    since the store does not say what the edit changed. A page holding a meeting block is
    a `meeting_transcript` timed by the meeting's start, any other an `other_document`.
    With what it left unmapped (`transcript_unlabelled`: a transcript naming no speaker)."""
    index: dict[str, int] = {}
    people: list[_Person] = []

    def ref(user: Mapping[str, Any]) -> int:
        uid = str(user.get("id") or "")
        if not uid:
            return -1
        if uid not in index:
            index[uid] = len(people)
            people.append(_Person(uid))
        who = people[index[uid]]
        who.name = who.name or str(user.get("name") or "")
        who.bot = who.bot or user.get("type") == "bot"
        return index[uid]

    ref(creator)
    turns: list[Turn] = []
    run: list[tuple[int, BlockSpan]] = []  # consecutive block spans of one creator

    def close() -> None:
        if run:
            who, first, last = run[0][0], run[0][1], run[-1][1]
            start, end = offset + first.char_start, offset + last.char_end
            turns.append(_turn("", ref=who, kind="", start=start, end=end))
            run.clear()

    unlabelled = 0
    for span in spans:
        if span.section:
            close()
            found = _section_turns(text, span, offset + span.char_start)
            if not found:
                unlabelled += 1
            turns.extend(found)
            continue
        who, editor = ref(span.created_by), ref(span.last_edited_by)
        if who >= 0 and editor >= 0 and editor != who:
            people[editor].edits = True
        if run and (who < 0 or run[-1][0] != who):
            close()
        run.append((who, span))
        if who < 0:
            close()
    close()
    participants = tuple(
        Participant(
            name=p.name,
            email="",
            store_id=p.store_id,
            non_human=p.bot,
            store_kind=SPEC.kind,
            edits_unattributed=p.edits,
        )
        for p in people
    )
    meeting = next(_meetings(blocks), None)
    turn_map = TurnMap(
        kind="meeting",
        item_type="other_document" if meeting is None else "meeting_transcript",
        item_time=None if meeting is None else _meeting_time(meeting),
        time_precision="section",
        recording_start=None,
        recording_link="",
        topic=topic,
        participants=participants,
        turns=_numbered(turns, participants),
        low_confidence=(),
        confidence_available=False,
    )
    return turn_map, {"transcript_unlabelled": unlabelled} if unlabelled else {}


# What a page or database mention reads as once its title is left out
# (`leave_out_mentions`): the same for every mention, so it names nothing.
MENTION_LEFT_OUT: Final = "[a linked page]"
# The mentions whose text is another page's title, which the store answers with that
# title only to an account that opens the page.
_TITLED_MENTIONS: Final = frozenset({"page", "database"})


def leave_out_mentions(value: Any) -> int:
    """Write every page and database mention in `value`, a page's blocks or properties
    at any depth, as MENTION_LEFT_OUT with no link, in place; how many. The store
    answers a mention's text with the mentioned page's title only to an account that
    opens that page, so a page read through one person's account holds a title only they
    may read."""
    if isinstance(value, list):
        return sum(leave_out_mentions(v) for v in value)
    if not isinstance(value, dict):
        return 0
    mention = value.get("mention")
    if value.get("type") == "mention" and isinstance(mention, dict):
        if mention.get("type") not in _TITLED_MENTIONS:
            return 0
        value["plain_text"], value["href"] = MENTION_LEFT_OUT, None
        return 1
    return sum(leave_out_mentions(v) for v in value.values())


def page_document(
    item: Mapping[str, Any],
    blocks: Sequence[Any],
    markdown: str,
    spans: Sequence[BlockSpan],
    *,
    uri: str,
) -> NativeDocument:
    """A read page as its copy: titled and linked as listed (`item`, a listed page's fields
    with its `properties` and its creator, `created_by`), its text its leading property
    lines (`page_facets`), then its blocks' Markdown, tagged by its properties and mapped
    by who wrote each block (`page_turn_map`, its offsets on the final text). Its counts,
    by reason: the property tags, values and lines dropped, and what the map left
    unmapped; the blocks the Markdown left out are the converter's count."""
    properties = item.get("properties")
    facets = page_facets(properties if isinstance(properties, Mapping) else {})
    text = "\n\n".join(part for part in ("\n".join(facets.lead), markdown) if part)
    created_by = item.get("created_by")
    creator: Mapping[str, Any] = created_by if isinstance(created_by, Mapping) else {}
    turn_map, unmapped = page_turn_map(
        blocks,
        spans,
        text,
        offset=len(text) - len(markdown),
        creator=creator,
        topic=str(item.get("name") or ""),
    )
    return NativeDocument(
        source_uri=uri,
        item_id=str(item["id"]),
        title=str(item.get("name") or ""),
        text=text,
        link=str(item.get("webViewLink") or ""),
        tags=facets.tags,
        revision=str(item.get("modifiedTime") or ""),
        ingested_format="blocks",
        modified_at=parse_iso_aware(item.get("modifiedTime")),
        created_at=parse_iso_aware(item.get("createdTime")),
        author=str(item.get("author") or ""),
        author_kind="bot" if creator.get("type") == "bot" else "person",
        status="current",
        item_type=turn_map.item_type,
        turn_map=turn_map,
        access=None,
        counts={**facets.dropped, **unmapped},
    )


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
    "MAX_LEAD_CHARS",
    "MAX_LEAD_LINES",
    "MAX_PROPERTY_TAGS",
    "MENTION_LEFT_OUT",
    "NOTION_QUEUE_MAX",
    "PAGE_IDS_PER_REQUEST",
    "PROPERTY_TAG",
    "QUEUE",
    "RETRY",
    "SETTLED",
    "SPEC",
    "STATE_TAG",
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
    "PageFacets",
    "Traversal",
    "UnsharePass",
    "creator_rule",
    "document_id",
    "entry",
    "excluded",
    "exposure_from_state",
    "exposure_tree",
    "generation_in",
    "holder_of",
    "in_excluded_data_source",
    "is_gone",
    "items_exposure",
    "leave_out_mentions",
    "lookup_cap",
    "mark_of",
    "page_document",
    "page_facets",
    "page_turn_map",
    "parent_of",
    "permission_paths",
    "reads_workspace",
    "split_window",
    "state_in",
    "stored_map",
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
