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
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from server.core.datetimes import iso_utc_ms, parse_iso_aware
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    by_item_id,
    capabilities,
    last_complete,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import ITEM_FIELDS

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

document_id = by_item_id("page_id")
synced_at = last_complete

SPEC = KindSpec(
    kind="notion",
    item_types=tuple(ITEM_FIELDS["notion"]),
    document_item_types=frozenset({""}),
    options=(AUTHOR_TAGS,),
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
    "MARKS",
    "NOTION_QUEUE_MAX",
    "QUEUE",
    "RETRY",
    "SETTLED",
    "SPEC",
    "TRAVERSAL",
    "UNREAD",
    "WAITING",
    "WALK_KEYS",
    "WINDOW_FLOOR",
    "Changes",
    "Exclusions",
    "Traversal",
    "document_id",
    "entry",
    "excluded",
    "generation_in",
    "holder_of",
    "in_excluded_data_source",
    "mark_of",
    "reads_workspace",
    "split_window",
    "state_in",
    "synced_at",
    "traversal_shown",
]
