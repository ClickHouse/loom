"""A page store source's workspace turn (`source_sync_notion.turn` sends a source with a
`workspace` item here): every page and data-source row shared with the integration, but
those its exclusion items keep out, each written as one document as the page turn
writes it (`source_sync_notion.read_page`, `write_page`).

Every turn first reads what changed since the stored stamp: the search's pages edited
after it, newest first, and the rows of each known data source edited after it. Then it
goes on with the generation, the reading of the whole workspace that spans turns
(`kinds.notion` tells its state): the search's every page, then its every data source,
then a queue of the pages, databases, data sources and windows of a data source's rows
by creation time found on the way. A read page's child pages and child databases join
the queue; a page whose stored copy has its revision is not read, and the pages and
data sources it held when last read join the queue in its place. A query the store
answers incomplete is split by creation time until it answers whole. Each page is
handled once a generation, and its mark is written after its outcome, so a page a turn
stops at is handled again. A turn stops between items once the pass's budget is spent;
the next one resumes from the stored queue. A generation starts when the last one is
done and a full reading is due, or when a full sync is asked for (once a request).

A page an exclusion keeps out, or one under a page or data source one keeps out, is not
written and not read further; one whose place cannot be told (a refused or failed
lookup on the way up, or deeper than `_MAX_ANCESTRY_HOPS`) is kept as it is and not
written. Once the queue is empty, the generation looks up each stored page it did not
list: one the store no longer has, has in the trash, or an exclusion now keeps out is
retired, by its own lookup alone; any other is kept and read in the next generation. A
generation that met an incomplete window at its narrowest retires nothing.
"""

from __future__ import annotations

import functools
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, Literal

from server.clients import notion
from server.clients._checked_access import Credential
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_notion as pages
from server.knowledge.domain import convert
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.kinds.notion import (
    CHECKPOINT,
    CHILD_PAGES,
    DATA_SOURCES,
    EXCLUDED,
    GONE,
    HANDLED,
    KEPT,
    LISTED,
    NOTION_QUEUE_MAX,
    QUEUE,
    SETTLED,
    TRAVERSAL,
    UNREAD,
    WAITING,
    WINDOW_FLOOR,
    Exclusions,
    Traversal,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_sync")

# Parents one page's place is walked up, at most: past it the page is kept unwritten.
_MAX_ANCESTRY_HOPS = 32  # not a setting: a bound on one page's lookups
# Pages, data sources and databases one turn keeps as read, the latest used first.
_OBJECTS_KEPT = 1_000  # not a setting: a bound on one turn's memory
# A child database's rows are documents of their own, read by their data source's query.
_LAYOUT = frozenset({"child_database"})
# The note of a generation that retires nothing.
_INCOMPLETE_NOTE = "workspace reading incomplete: nothing retired"


def _now() -> datetime:
    return datetime.now(UTC)


class _Verdict(Enum):
    """Where a page sits: under nothing an exclusion keeps out, under something one does,
    or it could not be told."""

    CLEAR = "clear"
    EXCLUDED = "excluded"
    UNKNOWN = "unknown"


@dataclass
class _Read:
    """Whether the turn read a page's blocks, so their children are known."""

    done: bool = False


@dataclass
class _W:
    """One workspace turn: the source, its token and result, the stored copies, the
    traversal and the maps it keeps, and what the turn read."""

    src: KnowledgeSource
    token: Credential
    result: sync.TurnResult
    run: sync.Pass
    stored: dict[str, dict[str, str]]
    trav: Traversal
    ex: Exclusions
    children: dict[str, str]
    data_sources: dict[str, str]
    queue: dict[str, str]
    # Bounds each map's ids (`knowledge_source_max_documents`).
    bound: int = 0
    pages_queued: int = 0
    # Objects read this turn by id, None for one the store answered 404 for.
    objects: OrderedDict[str, dict[str, Any] | None] = field(default_factory=OrderedDict)
    verdicts: dict[str, _Verdict] = field(default_factory=dict)
    # The pages and data sources each id held when last read, built once a turn.
    below: dict[str, list[tuple[str, str]]] | None = None
    # The stored pages this turn's retirement found an exclusion keeps out.
    excluded_now: set[str] = field(default_factory=set)
    # The pages this turn handled: the search and a data source's query can both list one.
    seen: set[str] = field(default_factory=set)

    @property
    def generation(self) -> int:
        return self.trav.generation


async def walk(
    src: KnowledgeSource,
    detail: dict[str, Any],
    stamp: str,
    token: Credential,
    run: sync.Pass,
    result: sync.TurnResult,
) -> None:
    """One workspace turn into `result`: the changes since `stamp`, then the generation
    as far as the pass's budget lets it go. Its state goes into `result.kind_state`."""
    stored = await sync.stored_copies_with_room(src, result)
    queue = _stored_map(detail.get(QUEUE))
    t = _W(
        src,
        token,
        result,
        run,
        stored,
        Traversal.of(detail.get(TRAVERSAL)),
        Exclusions.of(src.items),
        children=_stored_map(detail.get(CHILD_PAGES)),
        data_sources=_stored_map(detail.get(DATA_SOURCES)),
        queue=queue,
        bound=int(settings.knowledge_source_max_documents),
        pages_queued=sum(v.startswith("p:") for v in queue.values()),
    )
    listed_at = _now()
    requested = str(detail.get("requested_at") or "")
    asked = bool(detail.get("full")) and bool(requested) and requested != t.trav.for_request
    due = t.trav.phase == "done" and (not sync.valid_stamp(stamp) or sync.full_due(detail))
    if asked or due:
        _start(t, detail, listed_at, requested)
    try:
        if sync.valid_stamp(stamp):
            await _changes(t, stamp, listed_at)
        else:
            # The generation reads every page edited before its start.
            began = _time(t.trav.started_at) or listed_at
            at = began - timedelta(seconds=pages.SETTLE_S)
            result.newest = sync.capped(sync.stamp_of(at), at)
        if t.trav.phase == "listing" and result.status == "ok" and not result.cut:
            await _advance(t)
        if t.trav.phase == "retiring" and result.status == "ok" and not result.cut:
            await _retire(t)
    except pages.TurnStop as stop:
        pages.fail_turn(result, stop.error)
    _record(t)


def _stored_map(raw: Any) -> dict[str, str]:
    """A stored map of ids, its entries of any other form left out."""
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str)}


def _time(value: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _record(t: _W) -> None:
    """The traversal's state, as the turn left it, into the turn's kind state."""
    state = t.result.kind_state
    state[TRAVERSAL] = t.trav.state()
    state[CHILD_PAGES] = t.children
    state[DATA_SOURCES] = t.data_sources
    state[QUEUE] = t.queue
    # The turn's state merges into the stored one: an empty queue clears the time.
    state[CHECKPOINT] = _now().replace(microsecond=0).isoformat() if t.queue else ""


def _phase(t: _W, phase: str) -> None:
    t.trav.phase = phase
    log.info(
        "knowledge_source_sync: %s generation %d %s queue=%d",
        t.src.source_id,
        t.generation,
        phase,
        len(t.queue),
    )


def _start(t: _W, detail: dict[str, Any], listed_at: datetime, requested: str) -> None:
    """Begin a generation: every known root page, every known data source and what the
    last generation found and had not handled yet queued (a page found only in a page's
    blocks is known nowhere else), the search from its first page, and the given-up pages
    one more try."""
    newest = max(
        (kind.generation_in(v) for v in [*t.children.values(), *t.data_sources.values()]),
        default=0,
    )
    t.trav = Traversal(
        generation=max(t.trav.generation, newest) + 1,
        started_at=sync.stamp_of(listed_at),
        for_request=requested,
    )
    left = dict(t.queue)
    t.queue.clear()
    t.pages_queued = 0
    t.below = None
    t.result.walk_began = True
    _phase(t, "listing")
    for page_id, value in list(t.children.items()):
        holder = kind.holder_of(value)
        if not holder or (holder not in t.children and holder not in t.data_sources):
            _enqueue_page(t, page_id, holder)
    for data_source_id, value in list(t.data_sources.items()):
        _enqueue_data_source(t, data_source_id, kind.holder_of(value))
    for key, value in left.items():
        what, _, holder = value.partition(":")
        if what == "p":
            _enqueue_page(t, key, holder)
        elif what == "ds":
            _enqueue_data_source(t, key, holder)
        elif what == "db" and notion.valid_id(key):
            t.queue.setdefault(key, value)
        # A window is read again from its data source's own entry.
    # Like a full listing's, once a generation: a request's reset already granted its own.
    listed = str(detail.get("full_listed_at") or "")
    if not t.result.waits_reset_for and detail.get("retry_granted_for") != listed:
        t.result.retry_granted_for = listed
        sync.grant_retries(t.result, lambda _file_id, _reason: True)


def _ends(e: notion.VendorError) -> None:
    """A rate limit or a refused token ends the turn."""
    if pages.ends_turn(e):
        raise pages.TurnStop(e) from e


async def _read(
    t: _W, object_id: str, read: Callable[[Credential, str], Awaitable[dict[str, Any]]]
) -> dict[str, Any] | None:
    """An object by id, read once a turn while it stays among the latest used; None when
    the store answers 404. Any other failure raises."""
    if object_id in t.objects:
        t.objects.move_to_end(object_id)
        return t.objects[object_id]
    try:
        found: dict[str, Any] | None = await read(t.token, object_id)
    except notion.NotFound:
        found = None
    t.objects[object_id] = found
    if len(t.objects) > _OBJECTS_KEPT:
        t.objects.popitem(last=False)
    return found


def _gone(obj: dict[str, Any] | None) -> bool:
    """Whether the store no longer has an object read (None) or has it in the trash."""
    return obj is None or bool(obj.get("in_trash") or obj.get("archived"))


def _parent(parent: Any) -> tuple[str, str]:
    """What a `parent` names: (workspace, ''), (page | data_source | database | block,
    id), or ('', '') for a form not read here."""
    if not isinstance(parent, dict):
        return "", ""
    found = str(parent.get("type") or "")
    if found == "workspace":
        return "workspace", ""
    for name in ("page", "data_source", "database", "block"):
        if found == f"{name}_id":
            return name, str(parent.get(found) or "")
    return "", ""


def _holder(obj: dict[str, Any], given: str) -> str:
    """The page or data source a page sits in, '' for one at the workspace's top; for a
    page under a block or a database, the page the caller found it in (`given`)."""
    where, parent_id = _parent(obj.get("parent"))
    if where in ("page", "data_source"):
        return parent_id
    return "" if where == "workspace" else given


async def _ancestry(t: _W, obj: dict[str, Any]) -> _Verdict:
    """Whether a page sits under a page, data source or database an exclusion keeps out,
    walking its parents up: a parent this generation handled or kept out answers at once,
    one the store does not share is the top of what the integration sees. A refused or
    failed lookup, a parent of no known form, or the hop bound cannot tell. Each verdict
    is kept for the turn, for every parent the walk passed."""
    walked: list[str] = []
    parent = obj.get("parent")
    verdict = _Verdict.UNKNOWN
    for _ in range(_MAX_ANCESTRY_HOPS):
        where, parent_id = _parent(parent)
        if where == "workspace":
            verdict = _Verdict.CLEAR
            break
        if not notion.valid_id(parent_id):
            break
        if (known := t.verdicts.get(parent_id)) is not None:
            verdict = known
            break
        walked.append(parent_id)
        found = await _parent_of(t, where, parent_id)
        if isinstance(found, _Verdict):
            verdict = found
            break
        parent = found
    for parent_id in walked:
        t.verdicts[parent_id] = verdict
    return verdict


async def _parent_of(t: _W, where: str, parent_id: str) -> _Verdict | dict[str, Any]:
    """One step of `_ancestry`: the verdict a parent gives, or where it sits in turn."""
    if where == "block":
        try:
            page_id = await pages.block_page(t.token, parent_id)
        except notion.VendorError as e:
            _ends(e)
            return _Verdict.UNKNOWN
        if page_id is None:
            return _Verdict.UNKNOWN
        if not page_id:
            return _Verdict.CLEAR  # the workspace, or a block the store does not share
        return {"type": "page_id", "page_id": page_id}
    if where == "page":
        state = kind.state_in(t.children.get(parent_id), t.generation)
        if state == EXCLUDED:
            return _Verdict.EXCLUDED
        if state == HANDLED:
            return _Verdict.CLEAR
        if state == KEPT:
            return _Verdict.UNKNOWN
    if where == "data_source" and parent_id in t.ex.data_sources:
        return _Verdict.EXCLUDED
    read = {"page": notion.page, "data_source": notion.data_source, "database": notion.database}
    try:
        found = await _read(t, parent_id, read[where])
    except notion.VendorError as e:
        _ends(e)
        return _Verdict.UNKNOWN
    if found is None:
        return _Verdict.CLEAR  # not shared: what the integration sees starts below it
    if kind.excluded(found, t.ex):
        return _Verdict.EXCLUDED
    # A data source's database sits where `database_parent` says.
    up = found.get("database_parent") if where == "data_source" else found.get("parent")
    return up if isinstance(up, dict) else _Verdict.UNKNOWN


def _mark(t: _W, page_id: str, holder: str, state: str) -> None:
    """What this generation did with a page, recorded after its outcome."""
    _keep(t, t.children, page_id, kind.entry(holder, kind.mark_of(state, t.generation)))


def _keep(t: _W, held: dict[str, str], key: str, value: str) -> bool:
    """Record `key` in one of the maps; past their bound a new id is not recorded and the
    generation retires nothing, its reason `too_many_documents`."""
    if key not in held and len(held) >= t.bound:
        t.trav.incomplete = True
        t.result.held += 1
        return False
    held[key] = value
    return True


def _enqueue_page(t: _W, page_id: str, holder: str) -> None:
    """Queue a page this generation has not handled; past the queue's bound it waits in
    `child_pages` (`_refill`)."""
    if not notion.valid_id(page_id) or page_id in t.queue:
        return
    state = kind.state_in(t.children.get(page_id), t.generation)
    if state in SETTLED or state == WAITING:
        return
    if t.pages_queued < NOTION_QUEUE_MAX:
        t.queue[page_id] = f"p:{holder}"
        t.pages_queued += 1
    else:
        _mark(t, page_id, holder, WAITING)


def _enqueue_data_source(t: _W, data_source_id: str, holder: str) -> None:
    """Queue a data source this generation has not opened, and no excluded one."""
    if not notion.valid_id(data_source_id) or data_source_id in t.ex.data_sources:
        return
    stored = t.data_sources.get(data_source_id)
    if kind.generation_in(stored) == t.generation or data_source_id in t.queue:
        return
    mark = stored.rpartition("|")[2] if stored and "|" in stored else ""
    if _keep(t, t.data_sources, data_source_id, kind.entry(holder, mark)):
        t.queue[data_source_id] = f"ds:{holder}"


def _refill(t: _W) -> bool:
    """Move the pages waiting for a place back into the queue, in id order, as many as it
    holds; False when none waits."""
    waiting = sorted(k for k, v in t.children.items() if kind.state_in(v, t.generation) == WAITING)
    for page_id in waiting[: NOTION_QUEUE_MAX - t.pages_queued]:
        t.queue[page_id] = f"p:{kind.holder_of(t.children[page_id])}"
        t.pages_queued += 1
    return bool(waiting)


def _descend(t: _W, page_id: str) -> None:
    """Queue what a page held when last read: its page was not read this time."""
    if t.below is None:
        below: dict[str, list[tuple[str, str]]] = {}
        for child_id, value in t.children.items():
            below.setdefault(kind.holder_of(value), []).append(("p", child_id))
        for data_source_id, value in t.data_sources.items():
            below.setdefault(kind.holder_of(value), []).append(("ds", data_source_id))
        t.below = below
    for what, child_id in t.below.get(page_id, ()):
        if what == "p":
            _enqueue_page(t, child_id, page_id)
        else:
            _enqueue_data_source(t, child_id, page_id)


async def _handle(
    t: _W,
    page_id: str,
    holder: str,
    obj: dict[str, Any] | None = None,
    *,
    again: bool = False,
) -> bool:
    """Handle one page, once a generation unless `again` (an edit found since the stamp),
    and once a turn: its whole object is `obj` (a query's row) or read; a search's object
    is never used for more than its id. False when the turn must stop listing; the page
    is then not marked, so it is handled again."""
    gen = t.generation
    if not notion.valid_id(page_id) or page_id in t.seen:
        return True
    known = t.children.get(page_id)
    if not again and kind.state_in(known, gen) in SETTLED:
        return True
    holder = holder or kind.holder_of(known)
    if obj is None or not obj.get("url") or not obj.get("last_edited_time"):
        try:
            obj = await _read(t, page_id, notion.page)
        except notion.VendorError as e:
            _ends(e)
            _mark(t, page_id, holder, UNREAD)  # its lookup at the generation's end decides
            return True
    if obj is None or _gone(obj):
        _mark(t, page_id, holder, GONE)
        return True
    holder = _holder(obj, holder)
    verdict = _Verdict.EXCLUDED if kind.excluded(obj, t.ex) else await _ancestry(t, obj)
    if verdict is _Verdict.EXCLUDED:
        _mark(t, page_id, holder, EXCLUDED)
        t.trav.excluded += 1
        return True
    if verdict is _Verdict.UNKNOWN:
        _mark(t, page_id, holder, KEPT)  # fail closed: not written, its copy kept
        t.trav.ancestry_unknown += 1
        return True
    f = pages.page_item(obj)
    uri = sync.bound_source_uri(t.src, sync.source_uri_of(f))
    prior = t.stored.get(page_id)
    unsettled = bool(
        prior
        and prior["source_uri"] == uri
        and not pages.settled(f["modifiedTime"], prior.get("read_at", ""))
    )
    read = _Read()
    fetch_and_write = functools.partial(_fetch_and_write, t, f, uri, read)
    if not await sync.sync_item(
        t.src, f, uri, prior, t.run, t.result, fetch_and_write, refetch=unsettled
    ):
        return False
    if t.result.status in ("rate_limited", "credential_invalid"):
        return False
    if not read.done:
        _descend(t, page_id)
    _mark(t, page_id, holder, HANDLED)
    t.seen.add(page_id)
    t.result.documents_seen += 1
    return True


async def _fetch_and_write(t: _W, f: dict[str, Any], uri: str, read: _Read) -> str:
    """Read a page's blocks, queue the child pages and child databases they hold, and
    write the page, as `sync.sync_item` expects."""
    read_at = _now()
    found = await pages.read_page(t.token, t.result, f, layout=_LAYOUT)
    if isinstance(found, str):
        return found
    blocks, content, skipped = found
    read.done = True
    for child_id in convert.child_page_ids(blocks):
        _enqueue_page(t, child_id, f["id"])
    for database_id in convert.child_database_ids(blocks):
        if notion.valid_id(database_id) and database_id not in t.queue:
            t.queue[database_id] = f"db:{f['id']}"
    return await pages.write_page(t.src, t.result, f, uri, (content, skipped), read_at)


async def _changes(t: _W, stamp: str, listed_at: datetime) -> None:
    """What changed since `stamp`: the search's pages edited after it less the settle
    margin, newest first, and each known data source's rows edited after it. A search the
    store answers incomplete, or a query that fails, keeps the stamp."""
    since = sync.stamp_of((_time(stamp) or listed_at) - timedelta(seconds=pages.SETTLE_S))
    newest = ""
    cursor = ""
    while True:
        if bound := t.run.cut_by():
            t.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            return
        try:
            found = await notion.search(t.token, object_type="page", cursor=cursor)
        except notion.VendorError as e:
            _ends(e)
            t.result.mark(sync.TurnMark.INCOMPLETE_SEARCH)
            break
        if found.incomplete:
            t.result.mark(sync.TurnMark.INCOMPLETE_SEARCH)
        older = False
        for obj in found.results:
            edited = str(obj.get("last_edited_time") or "")
            if edited and edited < since:
                older = True
                break
            newest = max(newest, edited)
            if not await _handle(t, str(obj.get("id") or ""), _holder(obj, ""), again=True):
                return
        if older or not found.next_cursor:
            break
        cursor = found.next_cursor
    for data_source_id in list(t.data_sources):
        if data_source_id in t.ex.data_sources or not notion.valid_id(data_source_id):
            continue
        if bound := t.run.cut_by():
            t.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            return
        try:
            rows, whole = await notion.query_window(t.token, data_source_id, edited_after=since)
        except notion.VendorError as e:
            _ends(e)
            if e.refused:
                t.data_sources.pop(data_source_id, None)  # no longer shared
            else:
                t.result.mark(sync.TurnMark.INCOMPLETE_RESULT)
            continue
        if not whole:
            t.result.mark(sync.TurnMark.INCOMPLETE_RESULT)
        for row in rows:
            newest = max(newest, str(row.get("last_edited_time") or ""))
            if not await _handle(t, str(row.get("id") or ""), data_source_id, row, again=True):
                return
    t.result.newest = sync.capped(newest, listed_at - timedelta(seconds=pages.SETTLE_S))


async def _advance(t: _W) -> None:
    """Go on with the generation: the search's pages, its data sources, then the queue,
    until the pass's budget is spent (the turn is not marked, so leg one's stamp moves) or
    the turn must stop. With nothing left, the generation turns to retiring."""
    while t.result.status == "ok" and not t.result.cut:
        if t.run.cut_by():
            return
        if t.trav.search_step in ("pages", "data_sources"):
            if not await _search_step(t):
                return
            continue
        if not t.queue and not _refill(t):
            _phase(t, "retiring")
            return
        key, value = t.queue.popitem()
        if value.startswith("p:"):
            t.pages_queued -= 1
        try:
            go_on = await _drain(t, key, value)
        except pages.TurnStop:
            _requeue(t, key, value)
            raise
        if not go_on:
            _requeue(t, key, value)
            return


def _requeue(t: _W, key: str, value: str) -> None:
    """Put back an entry the turn stopped at; a window puts back its own rest."""
    if value.startswith("w:"):
        return
    if value.startswith("p:"):
        t.pages_queued += 1
    t.queue[key] = value


async def _search_step(t: _W) -> bool:
    """One page of the search's pages or data sources; False when the turn must stop."""
    object_type: Literal["page", "data_source"] = (
        "page" if t.trav.search_step == "pages" else "data_source"
    )
    try:
        found = await notion.search(t.token, object_type=object_type, cursor=t.trav.search_cursor)
    except notion.VendorError as e:
        _ends(e)
        if e.status == 400 and t.trav.search_cursor:
            t.trav.search_cursor = ""  # an expired cursor: the step starts over
            return True
        t.result.fail("failed", sync.client_error(e))
        return False
    if found.incomplete:
        t.trav.search_incomplete += 1  # the traversal and the queries list the rest
    for obj in found.results:
        found_id = str(obj.get("id") or "")
        if object_type == "page":
            _enqueue_page(t, found_id, _holder(obj, ""))
            continue
        where, parent_id = _parent(obj.get("database_parent"))
        if not kind.excluded(obj, t.ex):
            _enqueue_data_source(t, found_id, parent_id if where == "page" else "")
    t.trav.search_cursor = found.next_cursor
    if not found.next_cursor:
        t.trav.search_step = "data_sources" if object_type == "page" else "queue"
    return True


async def _drain(t: _W, key: str, value: str) -> bool:
    """Handle one queue entry; False when the turn must stop."""
    what, _, rest = value.partition(":")
    if what == "p":
        return await _handle(t, key, rest)
    if what == "db":
        await _open_database(t, key, rest)
        return True
    if what == "ds":
        await _open_data_source(t, key, rest)
        return True
    if what == "w":
        data_source_id, _, start = key.partition("@")
        return await _window(t, data_source_id, start, rest)
    return True  # an entry of no known form is dropped


async def _open_database(t: _W, database_id: str, holder: str) -> None:
    """A child database: each of its data sources queued. One the store refuses or fails
    on is left: the search lists its data sources."""
    try:
        db = await _read(t, database_id, notion.database)
    except notion.VendorError as e:
        _ends(e)
        return
    if db is not None and not _gone(db):
        for data_source_id in notion.data_source_ids(db):
            _enqueue_data_source(t, data_source_id, holder)


async def _open_data_source(t: _W, data_source_id: str, holder: str) -> None:
    """A data source: its rows queued as one window of creation time, from the floor to the
    generation's start (later rows are edits since the stamp). One gone, in the trash or
    kept out is forgotten; one the store fails on waits for the next generation."""
    if data_source_id in t.ex.data_sources:
        return
    try:
        found = await _read(t, data_source_id, notion.data_source)
    except notion.VendorError as e:
        _ends(e)
        if e.refused:
            t.data_sources.pop(data_source_id, None)
        return
    if _gone(found) or kind.excluded(found or {}, t.ex):
        t.data_sources.pop(data_source_id, None)
        return
    stored = kind.holder_of(t.data_sources.get(data_source_id))
    value = kind.entry(holder or stored, str(t.generation))
    if _keep(t, t.data_sources, data_source_id, value):
        t.queue[f"{data_source_id}@{WINDOW_FLOOR}"] = f"w:{t.trav.started_at}"


async def _window(t: _W, data_source_id: str, start: str, end: str) -> bool:
    """A window of a data source's rows by creation time: each row handled, oldest first.
    An answer the store says is incomplete is split in two; at its narrowest the rows it
    gave are handled and the generation retires nothing. A turn that stops puts back the
    window from the row it stopped at. False when the turn must stop."""
    if data_source_id in t.ex.data_sources or not notion.valid_id(data_source_id):
        return True
    try:
        rows, whole = await notion.query_window(
            t.token, data_source_id, created_from=start, created_before=end
        )
    except notion.VendorError as e:
        if pages.ends_turn(e):
            t.queue[f"{data_source_id}@{start}"] = f"w:{end}"  # the next turn runs it
            raise pages.TurnStop(e) from e
        if not e.refused:
            # Unlisted rows are looked up at the end; a generation that missed a window
            # retires nothing all the same.
            t.trav.incomplete = True
            t.result.note = t.result.note or f"data source {data_source_id}: query failed"
        return True
    if not whole:
        if (middle := kind.split_window(start, end)) is not None:
            t.trav.partitioned_queries += 1
            t.queue[f"{data_source_id}@{start}"] = f"w:{middle}"
            t.queue[f"{data_source_id}@{middle}"] = f"w:{end}"
            return True
        t.trav.incomplete = True
        t.result.mark(sync.TurnMark.INCOMPLETE_RESULT)

    def rest_from(row: dict[str, Any]) -> None:
        created = str(row.get("created_time") or "")
        resume = created if _time(created) is not None and created >= start else start
        t.queue[f"{data_source_id}@{resume}"] = f"w:{end}"

    for row in rows:
        if t.run.cut_by():
            rest_from(row)
            return False
        try:
            go_on = await _handle(t, str(row.get("id") or ""), data_source_id, row)
        except pages.TurnStop:
            rest_from(row)
            raise
        if not go_on:
            rest_from(row)
            return False
    return True


async def _retire(t: _W) -> None:
    """The generation's end: each stored page it did not list is looked up, and retired
    when the store no longer has it, has it in the trash, or an exclusion keeps it out
    (recorded as decided by `rule`); any other is kept, as a root of the next generation
    when it sits where the integration sees it. A generation that went incomplete retires
    nothing. A turn that stops keeps the phase, so the next turn goes on."""
    if t.trav.incomplete:
        t.result.note = t.result.note or _INCOMPLETE_NOTE
        _finish(t)
        return
    gen = t.generation
    listed = {
        d["file_id"]: d["source_uri"]
        for d in t.result.copies or ()
        if kind.state_in(t.children.get(d["file_id"]), gen) in LISTED
    }
    await sync.retire_absent(
        t.src,
        listed,
        functools.partial(_page_gone, t),
        t.run,
        t.result,
        mechanism_of=lambda file_id: "rule" if file_id in t.excluded_now else "listing",
    )
    if not t.result.cut and t.result.status == "ok":
        _finish(t)


async def _page_gone(t: _W, page_id: str) -> bool | None:
    """Whether a stored page the generation did not list is gone, by its own lookup; None
    when the turn must stop. A page this generation kept out answers without one."""
    gen = t.generation
    known = t.children.get(page_id)
    if kind.state_in(known, gen) == EXCLUDED:
        t.excluded_now.add(page_id)
        return True
    holder = kind.holder_of(known)
    try:
        obj = await _read(t, page_id, notion.page)
        if obj is None or _gone(obj):
            return True
        if kind.excluded(obj, t.ex) or await _ancestry(t, obj) is _Verdict.EXCLUDED:
            t.excluded_now.add(page_id)
            return True
        holder = _holder(obj, "")
    except notion.VendorError as e:
        if pages.ends_turn(e):
            pages.fail_turn(t.result, e)
            return None
    except pages.TurnStop as stop:
        pages.fail_turn(t.result, stop.error)
        return None
    # Kept: read again by the next generation, from where it sits.
    _mark(t, page_id, holder, KEPT)
    return False


def _finish(t: _W) -> None:
    """The generation is done: the maps keep what it handled, kept, kept out or could not
    read, and the full reading's end is recorded (`full_listed_at`)."""
    gen = t.generation
    keep = {HANDLED, KEPT, EXCLUDED, UNREAD}
    t.children = {k: v for k, v in t.children.items() if kind.state_in(v, gen) in keep}
    t.data_sources = {k: v for k, v in t.data_sources.items() if k not in t.ex.data_sources}
    t.result.waits = {k: v for k, v in t.result.waits.items() if k in t.children}
    t.queue.clear()
    t.pages_queued = 0
    now = _now().replace(microsecond=0)
    t.trav.done_at = now.isoformat()
    t.trav.search_cursor = ""
    t.result.kind_state["full_listed_at"] = now.isoformat()
    _phase(t, "done")


__all__ = ["walk"]
