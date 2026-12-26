"""A page store source's workspace turn (`source_sync_notion.turn` sends a source with a
`workspace` item here): every page and data-source row shared with the integration, but
those its exclusion items keep out, each written as one document as the page turn
writes it (`source_sync_notion.read_page`, `write_page`).

Every turn first handles again the pages a failure that may pass put off, then reads what
changed since the stamp: the search's pages edited after it, newest first, in a round
that resumes where the last turn's end left it. Rows are pages, so the search lists an
edited row too. Then it goes on with the source's id pass when it is due
(`source_sync_notion_unshare`), and with the generation, the reading of the whole
workspace that spans turns (`kinds.notion` tells its state): the search's every page, then
its every data source, then a queue of the pages, databases, data sources and windows of a
data source's rows by creation time found on the way. Each page is looked up once a
generation (a query's row arrives whole); a read page's child pages and child databases
join the queue, and a page whose stored copy has its revision has no block read, unless
`source_sync_notion.refetch_unchanged` asks for it: the pages and data sources it held
when last read join the queue in its place. A window's rows are read a result page at a
time; a query the store answers incomplete is split by creation time until it answers
whole, and one that fails is tried again by a later turn. Each page is handled once a
generation, and its mark is written after its outcome, so a page a turn stops at is
handled again. A turn stops between items once the pass's budget is spent, and is marked
cut; the next one resumes from the stored queue. A generation starts when the last one is
done and a full reading is due, or when a full sync is asked for (once a request); a
request to retry given-up pages gives them one more try in the current generation.

A page an exclusion keeps out, or one under a page or data source one keeps out, is not
written and not read further, and one whose creator an `exclude_creator` item names is
noted for the listing's unread record (`source_unread`); one whose place cannot be told
(a refused or failed lookup on the way up, or more than `_MAX_ANCESTRY_HOPS` lookups) is
kept as it is and not written until the generation reaches it again from a parent it
read. Once the queue is empty, the generation looks up each stored page it did not list:
one the store no longer has, has in the trash, or an exclusion now keeps out is retired,
by its own lookup alone; any other is kept and read in the next generation. A generation that met an
incomplete window at its narrowest, or a window that failed its every try, retires
nothing and records no full reading.
"""

from __future__ import annotations

import functools
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, Literal

from server.clients import notion
from server.clients._checked_access import Credential
from server.core.datetimes import iso_utc_ms, parse_iso_aware
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_notion as pages
from server.knowledge.app import source_sync_notion_unshare as unshare
from server.knowledge.app import source_unread
from server.knowledge.domain import convert, failures
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.kinds.notion import (
    CHANGES,
    CHECKPOINT,
    CHILD_PAGES,
    DATA_SOURCES,
    EXCLUDED,
    GONE,
    HANDLED,
    KEPT,
    LISTED,
    MARKS,
    NOTION_QUEUE_MAX,
    QUEUE,
    RETRY,
    SETTLED,
    TRAVERSAL,
    UNREAD,
    WAITING,
    WINDOW_FLOOR,
    Changes,
    Exclusions,
    Traversal,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_sync")

# Parents one page's place is looked up, at most: past them the page is kept unwritten.
_MAX_ANCESTRY_HOPS = 32  # not a setting: a bound on one page's lookups
# Pages, data sources and databases one turn keeps as read, the latest used first.
_OBJECTS_KEPT = 1_000  # not a setting: a bound on one turn's memory
# Queries one window of a data source's rows is sent, each in a later turn than the last.
_WINDOW_TRIES = 3  # not a setting: a bound on one window's retries
# A child database's rows are documents of their own, read by their data source's query.
_LAYOUT = frozenset({"child_database"})
# The note of a generation that retires nothing.
_INCOMPLETE_NOTE = "workspace reading incomplete: nothing retired"
# The marks a generation's end keeps: all but a page found gone (and a page waiting for a
# place in the queue, of which none is left once the queue is empty).
_KEPT_AT_END = frozenset(MARKS) - {GONE, WAITING}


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
    """What the turn's fetch of one page did: whether it read the page's blocks, so their
    children are known, and whether the page waits on a failure that may pass."""

    done: bool = False
    waited: bool = False


@dataclass
class _WorkspaceTurn:
    """One workspace turn: the source, its token and result, the stored copies, the
    traversal and the maps it keeps, and what the turn read."""

    src: KnowledgeSource
    token: Credential
    result: sync.TurnResult
    run: sync.Pass
    # Each page's newest searchable copy (`_newest_copies`): what its handling compares.
    stored: dict[str, dict[str, str]]
    trav: Traversal
    ex: Exclusions
    children: dict[str, str]
    data_sources: dict[str, str]
    queue: dict[str, str]
    changes: Changes = field(default_factory=Changes)
    # Every live copy, searchable or not, as the turn read them (`TurnResult.copies`):
    # where the generation's end finds each listed page's newest address.
    copies: list[dict[str, str]] = field(default_factory=list)
    # Bounds each map's ids (`knowledge_source_max_documents`).
    bound: int = 0
    pages_queued: int = 0
    # Queue entries a failure put off: the next turn's queue holds them.
    later: dict[str, str] = field(default_factory=dict)
    # Objects read this turn by id, None for one the store answered 404 for.
    objects: OrderedDict[str, dict[str, Any] | None] = field(default_factory=OrderedDict)
    # Parents whose verdict a walk told, which holds for every parent it passed.
    verdicts: dict[str, _Verdict] = field(default_factory=dict)
    # The pages and data sources each id held when last read, built once a turn.
    below: dict[str, list[tuple[str, str]]] | None = None
    # The stored pages this turn's retirement found an exclusion keeps out.
    excluded_now: set[str] = field(default_factory=set)
    # The pages this turn handled or put off to a later turn: not handled again in it.
    seen: set[str] = field(default_factory=set)
    # The address of each page this turn wrote, which its read of every copy predates.
    written: dict[str, str] = field(default_factory=dict)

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
    """One workspace turn into `result`: the pages a failure put off, the changes since the
    stamp, then the generation as far as the pass's budget lets it go. Its state goes into
    `result.kind_state`."""
    # The call keeps its read of every copy, searchable or not, as `result.copies`, each
    # searchable one whose revision has no turn map marked (`pages.stored_pages`).
    await pages.stored_pages(src, result)
    copies = result.copies
    assert copies is not None  # a turn that names no listed addresses reads every copy
    queue = _stored_map(detail.get(QUEUE))
    t = _WorkspaceTurn(
        src,
        token,
        result,
        run,
        _newest_copies(d for d in copies if d["searchable"]),
        Traversal.of(detail.get(TRAVERSAL)),
        Exclusions.of(src.items),
        copies=copies,
        children=_stored_map(detail.get(CHILD_PAGES)),
        data_sources=_stored_map(detail.get(DATA_SOURCES)),
        queue=queue,
        changes=Changes.of(detail.get(CHANGES)),
        bound=int(settings.knowledge_source_max_documents),
        pages_queued=sum(v.startswith("p:") for v in queue.values()),
    )
    listed_at = _now()
    # The changes keep a stamp of their own: the source's moves only on a whole turn.
    since = t.changes.since if sync.valid_stamp(t.changes.since) else stamp
    requested = str(detail.get("requested_at") or "")
    # A retry request is recorded as a full one with the failure classes it retries: it
    # keeps the generation, which a plain full request restarts, once a request.
    retry = failures.retry_classes(detail)
    new_request = bool(requested) and requested != t.trav.for_request
    asked = bool(detail.get("full")) and not retry and new_request
    due = t.trav.phase == "done" and (not sync.valid_stamp(since) or sync.full_due(detail))
    if asked or due:
        _start(t, detail, listed_at, requested)
    if retry and t.result.waits_reset_for:
        _retry_granted(t, detail.get("file_waits"))
    try:
        await _retry(t)
        if sync.valid_stamp(since):
            await _changes(t, since, listed_at)
        else:
            # The generation reads every page edited before its start.
            began = parse_iso_aware(t.trav.started_at) or listed_at
            at = began - timedelta(seconds=pages.SETTLE_S)
            t.changes = Changes(since=sync.capped(iso_utc_ms(at), at))
    except pages.TurnStop as stop:
        pages.fail_turn(result, stop.error)
    # Before the generation, whose budget would otherwise hold the source's bound back; the
    # generation's retirement leaves the pages the pass retired, and they leave the map of
    # pages, as the ones a generation finds gone do, so the next generation reads none.
    for page_id in await unshare.id_pass(src, token, detail, run, result):
        t.children.pop(page_id, None)
    try:
        if t.trav.phase == "listing" and _goes_on(t):
            await _advance(t)
        if t.trav.phase == "retiring" and _goes_on(t):
            await _retire(t)
    except pages.TurnStop as stop:
        pages.fail_turn(result, stop.error)
    _record(t)


def _newest_copies(copies: Iterable[dict[str, str]]) -> dict[str, dict[str, str]]:
    """Each page's copy of the newest revision, the latest read among those, by page id. A
    page that moved keeps its old copy while a hold defers that copy's retirement, at an
    address in any order to the new, so the order the store reads copies in tells none."""
    newest: dict[str, dict[str, str]] = {}
    for d in copies:
        kept = newest.get(d["file_id"])
        if kept is None or _recency(d) >= _recency(kept):
            newest[d["file_id"]] = d
    return newest


def _recency(copy: Mapping[str, str]) -> tuple[str, str]:
    """What orders a page's copies, the newest last: its revision, then its read time."""
    return copy["source_revision"], copy.get("read_at", "")


def _stored_map(raw: Any) -> dict[str, str]:
    """A stored map of ids, its entries of any other form left out."""
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str)}


def _goes_on(t: _WorkspaceTurn) -> bool:
    """Whether the turn goes on: nothing stopped it whole and the pass's bound did not cut
    it. A page that failed (`failed`) stops only itself."""
    return t.result.status in ("ok", "failed") and not t.result.cut


def _record(t: _WorkspaceTurn) -> None:
    """The traversal's state, as the turn left it, into the turn's kind state."""
    state = t.result.kind_state
    state[TRAVERSAL] = t.trav.state()
    state[CHANGES] = t.changes.state()
    state[CHILD_PAGES] = t.children
    state[DATA_SOURCES] = t.data_sources
    t.queue.update(t.later)
    state[QUEUE] = t.queue
    # The turn's state merges into the stored one: an empty queue clears the time.
    state[CHECKPOINT] = iso_utc_ms(_now()) if t.queue else ""
    t.result.newest = t.changes.since


def _cut(t: _WorkspaceTurn) -> bool:
    """Whether the pass's budget is spent; the turn is then marked cut, so it keeps the
    source's stamp and records no complete turn."""
    if bound := t.run.cut_by():
        t.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
        return True
    return False


def _phase(t: _WorkspaceTurn, phase: str) -> None:
    t.trav.phase = phase
    log.info(
        "knowledge_source_sync: %s generation %d %s queue=%d",
        t.src.source_id,
        t.generation,
        phase,
        len(t.queue),
    )


def _start(t: _WorkspaceTurn, detail: dict[str, Any], listed_at: datetime, requested: str) -> None:
    """Begin a generation: every known root page, every known data source and what the
    last generation found and had not handled yet queued (a page found only in a page's
    blocks is known nowhere else), the search from its first page, and the given-up pages
    one more try. A row of an excluded data source stays unread."""
    newest = max(
        (kind.generation_in(v) for v in [*t.children.values(), *t.data_sources.values()]),
        default=0,
    )
    t.trav = Traversal(
        generation=max(t.trav.generation, newest) + 1,
        started_at=iso_utc_ms(listed_at),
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
        if holder in t.ex.data_sources:
            continue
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


def _retry_granted(t: _WorkspaceTurn, stored: Any) -> None:
    """Put off to the turn's retries (`_retry`) each page a retry request's grant gave one
    more try (`sync.start_waits`): given up before the grant and waiting after it. The
    generation may have handled it already, so its mark sends it back."""
    if not isinstance(stored, dict):
        return
    waits = t.result.waits
    for page_id, entry in stored.items():
        if failures.given_up(entry) and page_id in waits and not failures.given_up(waits[page_id]):
            _mark(t, page_id, kind.holder_of(t.children.get(page_id)), RETRY)


def _ends(e: notion.VendorError) -> None:
    """A rate limit or a refused token ends the turn."""
    if notion.ends_turn(e):
        raise pages.TurnStop(e) from e


async def _read(
    t: _WorkspaceTurn,
    object_id: str,
    read: Callable[[Credential, str], Awaitable[dict[str, Any]]],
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


async def _ancestry(t: _WorkspaceTurn, obj: dict[str, Any]) -> _Verdict:
    """Whether a page sits under a page, data source or database an exclusion keeps out,
    walking its parents up: a parent this generation handled or kept out answers at once,
    one the store does not share is the top of what the integration sees. A refused or
    failed lookup, a parent of no known form, or more than `_MAX_ANCESTRY_HOPS` lookups
    cannot tell. A walk that tells keeps its verdict for the turn for every parent it
    passed, all of which sit where the page does; one that cannot keeps none, since a
    walk from a parent nearer the top, or the same lookup again, may tell."""
    walked: list[str] = []
    parent = obj.get("parent")
    verdict = _Verdict.UNKNOWN
    while True:
        where, parent_id = _parent(parent)
        if where == "workspace":
            verdict = _Verdict.CLEAR
            break
        if not notion.valid_id(parent_id):
            break
        if (known := _known(t, where, parent_id)) is not None:
            verdict = known
            break
        if len(walked) == _MAX_ANCESTRY_HOPS:
            break
        walked.append(parent_id)
        found = await _parent_of(t, where, parent_id)
        if isinstance(found, _Verdict):
            verdict = found
            break
        parent = found
    if verdict is not _Verdict.UNKNOWN:
        t.verdicts.update(dict.fromkeys(walked, verdict))
    return verdict


def _known(t: _WorkspaceTurn, where: str, parent_id: str) -> _Verdict | None:
    """What the turn knows of a parent with no lookup: this generation's mark of a page it
    handled or kept out, an excluded data source or database, or a walk's verdict."""
    if where == "page":
        state = kind.state_in(t.children.get(parent_id), t.generation)
        if state == HANDLED:
            return _Verdict.CLEAR
        if state == EXCLUDED:
            return _Verdict.EXCLUDED
    elif where in ("data_source", "database") and parent_id in t.ex.data_sources:
        return _Verdict.EXCLUDED
    return t.verdicts.get(parent_id)


async def _parent_of(t: _WorkspaceTurn, where: str, parent_id: str) -> _Verdict | dict[str, Any]:
    """One lookup of `_ancestry`: the verdict a parent gives, or where it sits in turn."""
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


def _mark(t: _WorkspaceTurn, page_id: str, holder: str, state: str) -> None:
    """What this generation did with a page, recorded after its outcome."""
    _keep(t, t.children, page_id, kind.entry(holder, kind.mark_of(state, t.generation)))


def _keep(t: _WorkspaceTurn, held: dict[str, str], key: str, value: str) -> bool:
    """Record `key` in one of the maps; past their bound a new id is not recorded and the
    generation retires nothing, its reason `too_many_documents`."""
    if key not in held and len(held) >= t.bound:
        t.trav.incomplete = True
        t.result.held += 1
        return False
    held[key] = value
    return True


def _enqueue_page(t: _WorkspaceTurn, page_id: str, holder: str) -> None:
    """Queue a page this generation is not done with and that waits for nothing (a place
    in the queue, or a later turn); past the queue's bound it waits in `child_pages`
    (`_refill`)."""
    if not notion.valid_id(page_id) or page_id in t.queue:
        return
    state = kind.state_in(t.children.get(page_id), t.generation)
    if state in SETTLED or state in (WAITING, RETRY):
        return
    if t.pages_queued < NOTION_QUEUE_MAX:
        t.queue[page_id] = f"p:{holder}"
        t.pages_queued += 1
    else:
        _mark(t, page_id, holder, WAITING)


def _enqueue_data_source(t: _WorkspaceTurn, data_source_id: str, holder: str) -> None:
    """Queue a data source this generation has not opened, and no excluded one."""
    if not notion.valid_id(data_source_id) or data_source_id in t.ex.data_sources:
        return
    stored = t.data_sources.get(data_source_id)
    if kind.generation_in(stored) == t.generation or data_source_id in t.queue:
        return
    last = str(kind.generation_in(stored) or "")  # the generation that last queried it
    if _keep(t, t.data_sources, data_source_id, kind.entry(holder, last)):
        t.queue[data_source_id] = f"ds:{holder}"


def _refill(t: _WorkspaceTurn) -> bool:
    """Move the pages waiting for a place back into the queue, in id order, as many as it
    holds; False when none waits."""
    waiting = sorted(k for k, v in t.children.items() if kind.state_in(v, t.generation) == WAITING)
    for page_id in waiting[: NOTION_QUEUE_MAX - t.pages_queued]:
        t.queue[page_id] = f"p:{kind.holder_of(t.children[page_id])}"
        t.pages_queued += 1
    return bool(waiting)


def _descend(t: _WorkspaceTurn, page_id: str) -> None:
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
    t: _WorkspaceTurn,
    page_id: str,
    holder: str,
    obj: dict[str, Any] | None = None,
    *,
    again: bool = False,
) -> bool:
    """Handle one page, once a generation unless `again` (an edit found since the stamp),
    and once a turn: its whole object is `obj` (a query's row) or read; a search's object
    is never used for more than its id. A page whose read or write fails on what may pass
    is put off to a later turn (`RETRY`). False when the turn must stop listing; the page
    is then not marked, so it is handled again."""
    gen = t.generation
    if not notion.valid_id(page_id) or page_id in t.seen:
        return True
    known = t.children.get(page_id)
    before = kind.state_in(known, gen)
    if not again and before in SETTLED:
        return True
    holder = holder or kind.holder_of(known)
    if obj is None or not obj.get("url") or not obj.get("last_edited_time"):
        try:
            obj = await _read(t, page_id, notion.page)
        except notion.VendorError as e:
            _ends(e)
            # Refused: its lookup at the generation's end decides. Failed: each later turn
            # reads it again, so an edit waits for no generation.
            _mark(t, page_id, holder, UNREAD if e.refused else RETRY)
            t.seen.add(page_id)
            t.result.note = t.result.note or f"page {page_id}: {sync.client_error(e)}"
            return True
    if obj is None or _gone(obj):
        _mark(t, page_id, holder, GONE)
        return True
    holder = _holder(obj, holder)
    verdict = _Verdict.EXCLUDED if kind.excluded(obj, t.ex) else await _ancestry(t, obj)
    if verdict is _Verdict.EXCLUDED:
        if before != EXCLUDED:
            t.trav.excluded += 1
        _note_creator_excluded(t, obj)
        _mark(t, page_id, holder, EXCLUDED)
        return True
    if verdict is _Verdict.UNKNOWN:
        if before != KEPT:
            t.trav.ancestry_unknown += 1
        _mark(t, page_id, holder, KEPT)  # fail closed: not written, its copy kept
        return True
    f = pages.page_item(obj)
    uri = _bound_uri(t, f)
    prior = t.stored.get(page_id)
    read = _Read()
    fetch_and_write = functools.partial(_fetch_and_write, t, f, uri, read)
    refetch = pages.refetch_unchanged(f, prior, uri)
    if not await sync.sync_item(
        t.src, f, uri, prior, t.run, t.result, fetch_and_write, refetch=refetch
    ):
        return False
    if not read.done:
        _descend(t, page_id)
    _mark(t, page_id, holder, RETRY if read.waited else HANDLED)
    t.seen.add(page_id)
    t.result.documents_seen += 1
    if before not in (HANDLED, RETRY):  # its generation's first: a listing's next page
        t.result.documents_walked += 1
    return True


def _note_creator_excluded(t: _WorkspaceTurn, obj: dict[str, Any]) -> None:
    """A kept-out page whose creator an `exclude_creator` item names, noted for the
    listing's unread record at the address its copy would have, under the item's index and
    never the creator (`kinds.notion.creator_rule`)."""
    if rule := kind.creator_rule(obj, t.src.items):
        source_unread.note("creator_excluded", _bound_uri(t, pages.page_item(obj)), rule_id=rule)


def _bound_uri(t: _WorkspaceTurn, f: dict[str, Any]) -> str:
    """The address a page's copy has in the turn's source, from its item `f`."""
    return sync.bound_source_uri(t.src, sync.source_uri_of(f))


async def _fetch_and_write(t: _WorkspaceTurn, f: dict[str, Any], uri: str, read: _Read) -> str:
    """Read a page's blocks, queue the child pages and child databases they hold, and
    write the page, as `sync.sync_item` expects."""
    read_at = _now()
    found = await pages.read_page(t.token, t.result, f, layout=_LAYOUT)
    if isinstance(found, str):
        outcome = found
    else:
        read.done = True
        for child_id in convert.child_page_ids(found.blocks):
            _enqueue_page(t, child_id, f["id"])
        for database_id in convert.child_database_ids(found.blocks):
            if notion.valid_id(database_id) and database_id not in t.queue:
                t.queue[database_id] = f"db:{f['id']}"
        outcome = await pages.write_page(t.src, t.result, f, uri, found, read_at)
        if outcome == "written":
            t.written[f["id"]] = uri
    # A stop `sync_item` goes on from is a run of waits whose dependencies answered.
    read.waited = outcome in ("waiting", "stop")
    return outcome


async def _retry(t: _WorkspaceTurn) -> None:
    """Handle again each page a failure that may pass put off (`RETRY`), once a turn and in
    any phase: a page whose blocks or write keep failing is given up once its wait runs
    out, and one whose read keeps failing is read again by each turn until it reads, the
    store refuses it or no longer has it."""
    put_off = f"|{kind.mark_of(RETRY, t.generation)}"
    for page_id in [k for k, v in t.children.items() if v.endswith(put_off)]:
        if _cut(t) or not await _handle(t, page_id, ""):
            return


async def _changes(t: _WorkspaceTurn, since: str, listed_at: datetime) -> None:
    """What changed since `since`: the search's pages edited after it less the settle
    margin, newest first, in a round that the pass's bound, a failed request or a stop
    leaves for the next turn to resume (`Changes`). A page whose stored copy holds the
    listed edit and has a turn map costs no read, and a row of an excluded data source
    none at all. Once the round meets an edit before the margin, or the search's end, the
    newest edit its first page listed is the next `since`, unless a search page of the
    round answered incomplete: that turn is marked, and `since` stays for the next round
    to list the same edits again."""
    margin = timedelta(seconds=pages.SETTLE_S)
    after = iso_utc_ms((parse_iso_aware(since) or listed_at) - margin)
    ch = t.changes
    while not _cut(t):
        try:
            found = await notion.search(t.token, object_type="page", cursor=ch.cursor)
        except notion.VendorError as e:
            _ends(e)
            if e.status == 400 and ch.cursor:
                ch.cursor = ""  # an expired cursor: the round starts over
                continue
            t.result.fail("failed", sync.client_error(e))
            return
        if found.incomplete:
            t.trav.search_incomplete += 1
            t.result.mark(sync.TurnMark.INCOMPLETE_SEARCH)
            ch.incomplete = True
        if not ch.cursor:
            edits = (str(o.get("last_edited_time") or "") for o in found.results)
            ch.newest = sync.capped(max(edits, default=""), listed_at - margin)
        older = False
        for obj in found.results:
            edited = str(obj.get("last_edited_time") or "")
            if edited and edited < after:
                older = True
                break
            if _cut(t) or not await _edited(t, obj, edited):
                return
        if older or not found.next_cursor:
            if not ch.incomplete:
                ch.since = max(since, ch.newest)
            ch.cursor, ch.newest, ch.incomplete = "", "", False
            return
        ch.cursor = found.next_cursor


async def _edited(t: _WorkspaceTurn, obj: dict[str, Any], edited: str) -> bool:
    """One page the search lists as edited since the stamp; False when the turn must stop."""
    page_id = str(obj.get("id") or "")
    if kind.in_excluded_data_source(obj, t.ex):
        return True
    prior = t.stored.get(page_id)
    if (
        prior
        and edited == prior["source_revision"]
        and pages.settled(edited, prior.get("read_at", ""))
        and not prior.get(pages.UNMAPPED)
    ):
        return True  # its stored copy holds the edit and its map
    return await _handle(t, page_id, _holder(obj, ""), again=True)


async def _advance(t: _WorkspaceTurn) -> None:
    """Go on with the generation: the search's pages, its data sources, then the queue,
    until the pass's budget is spent or the turn must stop. With nothing left, and nothing
    put off to the next turn, the generation turns to retiring."""
    while _goes_on(t) and not _cut(t):
        if t.trav.search_step in ("pages", "data_sources"):
            if not await _search_step(t):
                return
            continue
        if not t.queue and not _refill(t):
            if not t.later:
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


def _requeue(t: _WorkspaceTurn, key: str, value: str) -> None:
    """Put back an entry the turn stopped at; a window puts back its own rest."""
    if value.startswith("w:"):
        return
    if value.startswith("p:"):
        t.pages_queued += 1
    t.queue[key] = value


async def _search_step(t: _WorkspaceTurn) -> bool:
    """One page of the search's pages or data sources; False when the turn must stop. A
    row of an excluded data source is kept out by what the search says of it, unread, and
    counted each time it is listed: a mark would spend the map's bound on rows never read."""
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
        if object_type == "data_source":
            where, parent_id = _parent(obj.get("database_parent"))
            if not kind.excluded(obj, t.ex):
                _enqueue_data_source(t, found_id, parent_id if where == "page" else "")
        elif kind.in_excluded_data_source(obj, t.ex):
            t.trav.excluded += 1
        else:
            _enqueue_page(t, found_id, _holder(obj, ""))
    t.trav.search_cursor = found.next_cursor
    if not found.next_cursor:
        t.trav.search_step = "data_sources" if object_type == "page" else "queue"
    return True


async def _drain(t: _WorkspaceTurn, key: str, value: str) -> bool:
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
        end, _, failed = rest.partition("|")
        return await _window(t, data_source_id, start, end, int(failed) if failed.isdigit() else 0)
    return True  # an entry of no known form is dropped


async def _open_database(t: _WorkspaceTurn, database_id: str, holder: str) -> None:
    """A child database: each of its data sources queued. One kept out is left unread, and
    one the store refuses or fails on is left: the search lists its data sources."""
    if database_id in t.ex.data_sources:
        return
    try:
        db = await _read(t, database_id, notion.database)
    except notion.VendorError as e:
        _ends(e)
        return
    if db is not None and not _gone(db):
        for data_source_id in notion.data_source_ids(db):
            _enqueue_data_source(t, data_source_id, holder)


async def _open_data_source(t: _WorkspaceTurn, data_source_id: str, holder: str) -> None:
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


def _window_entry(end: str, failed: int) -> str:
    """A window's queue value: where it ends, and how many of its queries failed."""
    return f"w:{end}|{failed}" if failed else f"w:{end}"


async def _window(
    t: _WorkspaceTurn, data_source_id: str, start: str, end: str, failed: int
) -> bool:
    """A window of a data source's rows by creation time, read a result page at a time:
    each row handled, oldest first. A page the store says is incomplete splits the rest of
    the window in two; at its narrowest its rows are handled and the generation retires
    nothing. A query that fails is sent again by a later turn, `_WINDOW_TRIES` in all;
    past them the generation retires nothing. A turn that stops puts back the rest of the
    window, from the creation time of the last row it reached. False when the turn must
    stop."""
    if data_source_id in t.ex.data_sources or not notion.valid_id(data_source_id):
        return True
    at, cursor = start, ""  # where the rest of the window starts, and its next page

    def put_back(entry: str) -> None:
        t.queue[f"{data_source_id}@{at}"] = entry

    while True:
        if cursor and _cut(t):
            put_back(f"w:{end}")
            return False
        try:
            found = await notion.query_window(
                t.token, data_source_id, created_from=start, created_before=end, cursor=cursor
            )
        except notion.VendorError as e:
            if notion.ends_turn(e):
                put_back(_window_entry(end, failed))  # the next turn runs it
                raise pages.TurnStop(e) from e
            if e.refused:
                return True  # no longer shared: its rows are looked up at the generation's end
            if failed + 1 < _WINDOW_TRIES:
                t.later[f"{data_source_id}@{at}"] = _window_entry(end, failed + 1)
            else:
                t.trav.incomplete = True
                t.result.note = t.result.note or f"data source {data_source_id}: query failed"
            return True
        if found.incomplete:
            if (middle := kind.split_window(at, end)) is not None:
                t.trav.partitioned_queries += 1
                put_back(f"w:{middle}")
                t.queue[f"{data_source_id}@{middle}"] = f"w:{end}"
                return True
            t.trav.incomplete = True
            t.result.mark(sync.TurnMark.INCOMPLETE_RESULT)
        for row in found.results:
            created = str(row.get("created_time") or "")
            if sync.valid_stamp(created) and created > at:  # the form the query's bound takes
                at = created
            if _cut(t):
                put_back(f"w:{end}")
                return False
            try:
                go_on = await _handle(t, str(row.get("id") or ""), data_source_id, row)
            except pages.TurnStop:
                put_back(f"w:{end}")
                raise
            if not go_on:
                put_back(f"w:{end}")
                return False
        if not found.next_cursor:
            return True
        cursor = found.next_cursor


async def _retire(t: _WorkspaceTurn) -> None:
    """The generation's end: each stored page it did not list is looked up, and retired
    when the store no longer has it, has it in the trash, or an exclusion keeps it out
    (recorded as decided by `rule`); any other is kept, as a root of the next generation
    when it sits where the integration sees it. A generation that went incomplete retires
    nothing. A turn that stops keeps the phase, so the next turn goes on."""
    if t.trav.incomplete:
        t.result.note = _INCOMPLETE_NOTE  # it says more than a page's or a query's note
        _finish(t)
        return
    gen = t.generation
    # Each listed page at its newest address: where this turn wrote it, else its newest
    # copy's, searchable or not.
    newest = {k: d["source_uri"] for k, d in _newest_copies(t.copies).items()}
    listed = {
        page_id: uri
        for page_id, uri in (newest | t.written).items()
        if kind.state_in(t.children.get(page_id), gen) in LISTED
    }
    await sync.retire_absent(
        t.src,
        listed,
        functools.partial(_page_gone, t),
        t.run,
        t.result,
        mechanism_of=lambda file_id: "rule" if file_id in t.excluded_now else "listing",
    )
    if _goes_on(t):
        _finish(t)


async def _page_gone(t: _WorkspaceTurn, page_id: str) -> bool | None:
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
        if notion.ends_turn(e):
            pages.fail_turn(t.result, e)
            return None
    except pages.TurnStop as stop:
        pages.fail_turn(t.result, stop.error)
        return None
    # Kept: read again by the next generation, from where it sits.
    _mark(t, page_id, holder, KEPT)
    return False


def _finish(t: _WorkspaceTurn) -> None:
    """The generation is done: the maps keep what it handled, kept, kept out, could not
    read or put off. A generation that retired by its listing records the full reading's
    end (`full_listed_at`); one that went incomplete records none, so the next one starts
    once the full interval since the last complete one has passed."""
    gen = t.generation
    t.children = {k: v for k, v in t.children.items() if kind.state_in(v, gen) in _KEPT_AT_END}
    t.data_sources = {k: v for k, v in t.data_sources.items() if k not in t.ex.data_sources}
    t.result.waits = {k: v for k, v in t.result.waits.items() if k in t.children}
    t.queue.clear()
    t.pages_queued = 0
    now = _now()
    t.trav.done_at = iso_utc_ms(now)
    t.trav.search_cursor = ""
    if not t.trav.incomplete:
        # In the form every turn records a full listing's end in (`source_sync`).
        t.result.kind_state["full_listed_at"] = now.replace(microsecond=0).isoformat()
    _phase(t, "done")


__all__ = ["walk"]
