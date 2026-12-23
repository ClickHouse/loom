"""The `notion` kind's spec: its pages and database rows, located by page id. Pure: no
I/O. The client is `server.clients.notion` and the turns
`server.knowledge.app.source_sync_notion` and `source_sync_notion_workspace`.

A source with a `workspace` item reads every page and data-source row shared with its
integration, but those its exclusion items keep out, over a traversal that spans turns.
Its sync state keeps the traversal as ids, counts and times, never titles:

- `traversal`: the generation (one full reading of the workspace), its phase, the search
  step and cursor, and its counters (`Traversal`).
- `child_pages`: each page the source knows, `<holder>|<mark>`. The holder is the page
  or data source it sits in, '' for a root; the mark says what the generation did with
  it (`MARKS`), and a mark of an older generation says nothing of this one.
- `data_sources`: each data source the source knows, `<holder>|<generation>`, the
  generation that last queried it.
- `queue`: the work left in the generation. A page is `p:<holder>`, a database
  `db:<holder>`, a data source `ds:<holder>`, and a window of a data source's rows by
  creation time is keyed `<data source>@<from>` with `w:<before>`. Page entries are
  bounded by NOTION_QUEUE_MAX; a page found past it waits in `child_pages` (`WAITING`).
- `checkpoint_at`: when the last turn that left work in the queue ended; '' with none left.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import Any, Final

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
TRAVERSAL, QUEUE, DATA_SOURCES, CHECKPOINT, CHILD_PAGES = (
    "traversal",
    "queue",
    "data_sources",
    "checkpoint_at",
    "child_pages",
)
# The sync-state keys a source keeps only while it holds a workspace item.
WALK_KEYS: Final = (TRAVERSAL, QUEUE, DATA_SOURCES, CHECKPOINT)
# What a generation did with a page, as its mark's prefix before the generation number:
# read (written, unchanged or held back), kept out by an exclusion, kept unread because
# where it sits could not be told, found gone (not found or in the trash), unread (the
# store refused or failed the read), or found and waiting for a place in the queue.
HANDLED, EXCLUDED, KEPT, GONE, UNREAD, WAITING = "", "-", "k", "x", "u", "p"
MARKS: Final = (HANDLED, EXCLUDED, KEPT, GONE, UNREAD, WAITING)
# The marks a generation is done with: the page is not handled again in it.
SETTLED: Final = frozenset({HANDLED, EXCLUDED, KEPT, GONE, UNREAD})
# The marks whose stored copy a generation's end keeps without a lookup.
LISTED: Final = frozenset({HANDLED, KEPT})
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


def excluded(obj: Mapping[str, Any], ex: Exclusions) -> bool:
    """Whether an exclusion keeps out a page or a data source read whole: an excluded data
    source, a row of one, or a page an excluded person or integration created."""
    if obj.get("object") == "data_source" and str(obj.get("id") or "") in ex.data_sources:
        return True
    parent = obj.get("parent")
    if isinstance(parent, Mapping) and str(parent.get("data_source_id") or "") in ex.data_sources:
        return True
    creator = obj.get("created_by")
    return isinstance(creator, Mapping) and str(creator.get("id") or "") in ex.creators


def _parsed(stamp: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def stamp_of(at: datetime) -> str:
    """`at` in UTC, as the store writes its times: RFC 3339 with milliseconds."""
    utc = at.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def split_window(start: str, end: str) -> str | None:
    """The middle of the creation-time window [`start`, `end`), where it splits in two;
    None when the window is a second or narrower, or either end is no time."""
    a, b = _parsed(start), _parsed(end)
    if a is None or b is None or b - a <= _NARROWEST:
        return None
    return stamp_of(a + (b - a) / 2)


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
    # A data-source window stayed incomplete at its narrowest: the generation retires nothing.
    incomplete: bool = False
    search_incomplete: int = 0
    partitioned_queries: int = 0
    excluded: int = 0
    ancestry_unknown: int = 0

    @classmethod
    def of(cls, raw: Any) -> Traversal:
        """A stored traversal; a fresh one (no generation, done) when it is not one."""
        if not isinstance(raw, Mapping):
            return cls()
        fresh = cls()
        values: dict[str, Any] = {}
        for f in fields(cls):
            value = raw.get(f.name, getattr(fresh, f.name))
            if type(value) is not type(getattr(fresh, f.name)):
                return cls()
            values[f.name] = value
        found = cls(**values)
        if found.phase not in PHASES or found.search_step not in STEPS or found.generation < 0:
            return cls()
        return found

    def state(self) -> dict[str, Any]:
        return asdict(self)


def traversal_shown(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a reader sees of a workspace source's traversal: its generation, phase and
    counters, the pages its queue holds and when a turn last left work in it; None for a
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
    "NOTION_QUEUE_MAX",
    "SPEC",
    "WINDOW_FLOOR",
    "Exclusions",
    "Traversal",
    "document_id",
    "entry",
    "excluded",
    "generation_in",
    "holder_of",
    "mark_of",
    "reads_workspace",
    "split_window",
    "stamp_of",
    "state_in",
    "synced_at",
    "traversal_shown",
]
