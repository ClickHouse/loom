"""Pass records and listing progress of document sources: what one ingestion pass of a
source did, and how far the source's current listing has come. Pure: no I/O.

Every pass of every engine leaves one record per copy namespace (`PassRecord`): the
source's home namespace and, for a source whose copies live in its namespace's mirror
(`copies_in_mirror`), the mirror too, which alone holds the counts read off the mirror's
copies (`copy_records`). A source's sync state keeps its current listing's progress
beside the full-listing time (`ListingProgress`, under `LISTING`): in its namespace row,
or in its mirror row for a mirrored native source and a worker source whose owner's copy
the sync keeps (`listing_in_mirror`). Each turn that ends adds what it did (`advance`),
so its documents and pages only rise across the turns of one listing. Only a turn that
lists the source from its start begins a listing, where none runs: a turn that lists
only what changed since adds to the pass records and the write rate, never to the
listing, so a listing that ended stays as it is, and a source no listing was kept for
shows none until such a turn. `progress_view` decides what a reader is shown of it: a
source whose counts not every reader of its namespace may see (`counts_shown`) shows
them only the documents they may read."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from server.knowledge.domain import recording_scope, slack
from server.knowledge.domain.assigned_source import (
    MAPPED_READERS,
    PUSH_READER,
    TABLE_READER,
    AssignedSourceRefused,
    decode_assigned_source,
)
from server.knowledge.domain.kinds import linear, notion
from server.knowledge.domain.mcp_worker_source import worker_copied
from server.knowledge.domain.source_worker_schedule import WITHHELD_PUTS
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    is_assigned,
    is_worker_source,
    item_key,
    mirror_synced,
    reads_issues,
    served,
)

Engine = Literal["native", "worker", "mapped", "table", "push", "crawl"]
Trigger = Literal["schedule", "request", "hint", "qualify", "full"]
Status = Literal["ok", "partial", "failed", "held"]
Scope = Literal["all", "admitted"]

# The sync state's keys: the current listing's progress, and of the worker turn whose
# commits wrote the state's `counts`, that turn (none once a claim folded in the counts
# of one that lapsed), when it was claimed and the estimate its listing sent. A turn bound
# to a revision of the spec names itself in `turn` and writes none of them, so they
# still name the turn before it.
LISTING = "listing"
COUNTS_TURN = "counts_turn"
TURN_STARTED = "turn_started_at"
TURN_ESTIMATE = "turn_estimate"
# The item keys a native kind's turn listed whole, which its progress counts done.
LISTED_ITEMS = "listed_items"


def _number(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _known(value: Any) -> int | None:
    """A count a sync state holds; None for one it does not know."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def engine_of(src: KnowledgeSource) -> Engine:
    """How `src` is read: `crawl` for a crawl credential; a source assigned to a worker
    subject by its reader, `table`, `push`, `mapped` for a mapped reader and `worker` for
    any other; `worker` for an MCP worker's source; `native` otherwise."""
    if src.credential_mode == "crawl":
        return "crawl"
    if is_assigned(src):
        try:
            reader = decode_assigned_source(src)[0].reader
        except AssignedSourceRefused:
            reader = ""
        if reader == TABLE_READER:
            return "table"
        if reader == PUSH_READER:
            return "push"
        return "mapped" if reader in MAPPED_READERS else "worker"
    return "worker" if is_worker_source(src) else "native"


@dataclass(frozen=True, slots=True)
class PassRecord:
    """One pass of one source in one copy namespace (`namespace`, its home or its mirror).
    `actor` is the sync actor that ran it; the counts are documents. `hint_first` and
    `poll_first` are the documents it wrote when a change notification or the schedule
    started it."""

    org: str
    namespace: str
    source_id: str
    home_namespace: str
    source_name: str
    pass_id: str
    actor: str
    engine: Engine
    trigger: Trigger
    full: bool
    complete: bool
    status: Status
    started_at: datetime
    ended_at: datetime
    listed: int = 0
    written: int = 0
    unchanged: int = 0
    retired: int = 0
    failed: int = 0
    withheld: int = 0
    total_estimate: int | None = None
    hint_first: int = 0
    poll_first: int = 0


def status_of_native(turn_status: str, complete: bool) -> Status:
    """A native turn's pass status: `ok` when it ran to its listing's end, `partial` when
    it ended ok short of it, `held` when governed state could not be read, else `failed`."""
    if turn_status == "ok":
        return "ok" if complete else "partial"
    return "held" if turn_status == "blocked" else "failed"


def status_of_worker(error: str, listing: str, absent_held: int) -> Status:
    """A worker turn's pass status: `failed` with an error, `held` while the share guard
    holds the retirement it found, `partial` for a listing that goes on, else `ok`."""
    if error:
        return "failed"
    if absent_held > 0:
        return "held"
    return "partial" if listing == "partial" else "ok"


# The worker counts of documents not written for a reason of their own, not a failure.
_WITHHELD = ("over_cap", *WITHHELD_PUTS)


def worker_counts(counts: Mapping[str, Any], retired: int) -> dict[str, int]:
    """A worker, table or push turn's record counts, from the counts its commits carried
    and the copies they retired."""
    n = {k: _number(v) for k, v in counts.items()}
    return {
        "listed": n.get("listed", 0),
        "written": n.get("uploaded", 0),
        "unchanged": n.get("unchanged", 0),
        "retired": retired,
        "failed": n.get("failed", 0) + n.get("too_large", 0) + n.get("over_budget", 0),
        "withheld": sum(n.get(k, 0) for k in _WITHHELD),
    }


def documents_passed(counts: Mapping[str, Any]) -> int:
    """The documents a worker turn's committed pages named: `passed`, or the documents it
    listed when its worker counts no pages (an older one)."""
    passed = counts.get("passed")
    if isinstance(passed, int) and not isinstance(passed, bool):
        return _number(passed)
    return _number(counts.get("listed"))


@dataclass(frozen=True, slots=True)
class ListingProgress:
    """A source's current listing, as the sync state keeps it: when its first turn started
    and when it ended ('' while it runs), ISO UTC; the pages and documents of the turns
    that ended, its pages None once one of them counted none (a native turn, or one of a
    worker that counts none); the listing's estimate of its documents; and the most
    documents one native turn listed of those each turn lists again, which the base holds
    once."""

    started_at: str
    ended_at: str = ""
    base_pages: int | None = 0
    base_done: int = 0
    total_estimate: int | None = None
    relisted: int = 0

    @classmethod
    def of(cls, detail: Mapping[str, Any]) -> ListingProgress | None:
        """The listing a sync state `detail` holds; None without one, or for one this
        build cannot read."""
        raw = detail.get(LISTING)
        if not isinstance(raw, Mapping) or not _text(raw.get("started_at")):
            return None
        return cls(
            started_at=_text(raw.get("started_at")),
            ended_at=_text(raw.get("ended_at")),
            base_pages=_known(raw.get("base_pages")),
            base_done=_number(raw.get("base_done")),
            total_estimate=_known(raw.get("total_estimate")),
            relisted=_number(raw.get("relisted")),
        )

    def stored(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "base_pages": self.base_pages,
            "base_done": self.base_done,
            "total_estimate": self.total_estimate,
            "relisted": self.relisted,
        }


def advance(
    prev: ListingProgress | None,
    *,
    now: str,
    pages: int | None,
    done: int,
    complete: bool,
    total_estimate: int | None,
) -> ListingProgress | None:
    """The listing once a worker turn ended at `now`: `prev` with the turn's `pages` and
    `done` documents added, its pages unknown once a turn counted none (None); ended at
    `now` when the turn reached its end (`complete`); with the estimate the turn sent, or
    the one it kept. A turn that lists from the source's start begins its listing at its
    first commit, so one that finds `prev` ended, or no listing, listed only what changed
    since: `prev` stays as it is."""
    if prev is None or prev.ended_at:
        return prev
    return ListingProgress(
        started_at=prev.started_at,
        ended_at=now if complete else "",
        base_pages=None if prev.base_pages is None or pages is None else prev.base_pages + pages,
        base_done=prev.base_done + done,
        total_estimate=prev.total_estimate if total_estimate is None else total_estimate,
        relisted=prev.relisted,
    )


def advance_native(
    prev: ListingProgress | None,
    *,
    started: str,
    now: str,
    seen: int,
    carried: int,
    complete: bool,
    begins: bool,
    reopens: bool = False,
    walked: int | None = None,
) -> ListingProgress | None:
    """`advance` for a native turn that started at `started` and saw `seen` documents,
    `carried` of them read where the last turn stopped (`documents_carried`), which the
    listing adds. The rest each turn lists again from the same start, so the listing holds
    the most of them one of its turns saw. A chat source's listing holds, in place of what
    its turns carried, the documents its channels' walks counted (`walked`,
    `walked_documents`), never fewer than it held: a walk that starts again inside the
    listing counts its channel's history once. Where no listing runs, a turn that `begins`
    one, listing the source from its start (`begins_listing`), starts it; one that
    `reopens` the listing that ended, by reading from its start an item the source gained
    (`TurnResult.item_began`), goes on with it; any other leaves `prev` as it is, None
    included. No native kind counts its listing's pages or estimates its documents."""
    if prev is None or prev.ended_at:
        if begins:
            prev = ListingProgress(started)
        elif prev is None or not reopens:
            return prev
    # What the listing holds past the documents its turns list again.
    held = max(0, prev.base_done - prev.relisted)
    held = held + carried if walked is None else max(held, walked)
    relisted = max(prev.relisted, seen - carried)
    return ListingProgress(
        started_at=prev.started_at,
        ended_at=now if complete else "",
        base_pages=None,
        base_done=held + relisted,
        relisted=relisted,
    )


@dataclass(frozen=True, slots=True)
class TurnCounts:
    """What one worker turn did to its source's listing: the turn, when it was claimed,
    the pages (None from a worker that counts none) and documents its commits that landed
    named, and its listing's estimate."""

    turn: str
    started_at: str
    pages: int | None
    done: int
    total_estimate: int | None


def turn_counts(detail: Mapping[str, Any]) -> TurnCounts | None:
    """The worker turn whose commits a sync state `detail` holds; None without one, and
    while the turn it names wrote no counts (`COUNTS_TURN`), as one bound to a revision,
    whose state keeps the last turn's, or one whose lapse a claim folded in."""
    turn = _text(detail.get("turn"))
    if not turn or detail.get(COUNTS_TURN) != turn:
        return None
    counts = detail.get("counts")
    counts = counts if isinstance(counts, Mapping) else {}
    return TurnCounts(
        turn=turn,
        started_at=_text(detail.get(TURN_STARTED)),
        pages=_known(counts.get("pages")),
        done=documents_passed(counts),
        total_estimate=_known(detail.get(TURN_ESTIMATE)),
    )


def running_turn(detail: Mapping[str, Any]) -> TurnCounts | None:
    """`turn_counts` of a turn that has not sent its last commit: one that runs, or one
    that ran past its bound and was not folded in yet (`lapsed`). A turn that ended is
    folded in by its last commit."""
    return None if detail.get("turn_done") is True else turn_counts(detail)


def fold(
    prev: ListingProgress | None, turn: TurnCounts, *, now: str, complete: bool
) -> ListingProgress | None:
    """The listing once the worker `turn` ended at `now`, `complete` when its listing
    reached its end (`advance`)."""
    return advance(
        prev,
        now=now,
        pages=turn.pages,
        done=turn.done,
        complete=complete,
        total_estimate=turn.total_estimate,
    )


def lapsed(
    detail: Mapping[str, Any], *, now: str
) -> tuple[TurnCounts, ListingProgress | None] | None:
    """The worker turn a sync state `detail` names that never sent its last commit, with
    the listing once its counts are folded in as of `now` (`fold`); None when the last
    turn ended, or a claim folded it in already. Asked only once a new turn holds the
    lease, so the turn it names commits nothing more."""
    turn = running_turn(detail)
    if turn is None:
        return None
    return turn, fold(ListingProgress.of(detail), turn, now=now, complete=False)


@dataclass(frozen=True, slots=True)
class KindProgress:
    """What a native kind's sync state says of the current listing's items: how many it
    reads and how many of them it read whole; None for a kind that names no items."""

    items_done: int | None = None
    items_total: int | None = None


def _walked_channels(detail: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The entries of the channels a chat source's walks read (`slack.walks_read`), from
    its sync state `detail`."""
    channels = detail.get("slack_channels")
    if not isinstance(channels, Mapping):
        return []
    return [e for e in channels.values() if isinstance(e, Mapping) and slack.walks_read(e)]


def _chat(detail: Mapping[str, Any], src: KnowledgeSource) -> KindProgress:
    """A chat source's channels its walks read: each done once a walk reached its read
    floor and while no later walk of it is open (`before`, where that walk goes on)."""
    read = [
        bool(_text(e.get("walked_at"))) and not _text(e.get("before"))
        for e in _walked_channels(detail)
    ]
    return KindProgress(sum(read), len(read)) if read else KindProgress()


def walked_documents(src: KnowledgeSource, detail: Mapping[str, Any]) -> int | None:
    """Of a chat source, the documents its channels' walks counted, each channel's newest
    walk once (`walk_documents`, which a walk that starts again counts afresh); None for
    any other kind, whose turns add what they carried."""
    if src.kind != "slack":
        return None
    counts = (_text(e.get("walk_documents")) for e in _walked_channels(detail))
    return sum(int(n) for n in counts if n.isdecimal())


def _listed_roots(*types: str) -> Callable[[Mapping[str, Any], KnowledgeSource], KindProgress]:
    """A kind whose items of `types` its turn lists whole: each done once the last turn
    listed it (`LISTED_ITEMS`)."""

    def signal(detail: Mapping[str, Any], src: KnowledgeSource) -> KindProgress:
        listed = detail.get(LISTED_ITEMS)
        done = {k for k in listed if isinstance(k, str)} if isinstance(listed, list) else set()
        keys = {item_key(i) for i in src.items if i.get("type") in types and "id" in i}
        return KindProgress(len(keys & done), len(keys)) if keys else KindProgress()

    return signal


_projects = _listed_roots("project")
_pages = _listed_roots("page", "database")


def _wiki(detail: Mapping[str, Any], src: KnowledgeSource) -> KindProgress:
    """A page store source's items: of a workspace source, its workspace, done while no
    generation of its traversal runs (`kinds.notion.Traversal`); of any other, its pages
    and databases, each done once a turn listed it."""
    if not notion.reads_workspace(src.items):
        return _pages(detail, src)
    return KindProgress(int(notion.Traversal.of(detail.get(notion.TRAVERSAL)).phase == "done"), 1)


def _tracker(detail: Mapping[str, Any], src: KnowledgeSource) -> KindProgress:
    """A tracker source's items: of one of team or workspace items (`reads_issues`), the
    teams whose issues its turns read, each done once its own issue stream ended and it
    joined the source's shared stream (`linear.TEAM_SETTLED`); of one of project items, its
    projects, each done once a turn listed it."""
    if not reads_issues(src):
        return _projects(detail, src)
    teams = detail.get(linear.TEAMS_STATE)
    named = linear.issue_teams(src)
    read = [
        bool(entry.get(linear.TEAM_SETTLED))
        for team_id, entry in (teams.items() if isinstance(teams, Mapping) else ())
        if isinstance(entry, Mapping)
        and entry.get("status") in linear.TEAM_READ
        and (named is None or team_id in named)
    ]
    return KindProgress(sum(read), len(read)) if read else KindProgress()


# The sync-state key of a Drive source's reconciliation in a content namespace while it runs
# (`source_sync_content`): a listing over as many turns as it takes.
CONTENT_RECONCILE = "content_reconcile"


def _folder(detail: Mapping[str, Any], src: KnowledgeSource) -> KindProgress:
    """A Drive source's items: of one in a content namespace, its reconciliation, not done
    while it runs (CONTENT_RECONCILE), so its listing ends with its last turn; any other
    names none."""
    if isinstance(detail.get(CONTENT_RECONCILE), Mapping):
        return KindProgress(0, 1)
    return KindProgress()


# Each native kind's own progress signal; a kind without one shows its documents alone.
PROGRESS_SIGNALS: Mapping[str, Callable[[Mapping[str, Any], KnowledgeSource], KindProgress]] = {
    "slack": _chat,
    "notion": _wiki,
    "linear": _tracker,
    "gdrive": _folder,
}


def kind_progress(src: KnowledgeSource, detail: Mapping[str, Any]) -> KindProgress:
    signal = PROGRESS_SIGNALS.get(src.kind)
    return signal(detail, src) if signal is not None else KindProgress()


def _reads_on(src: KnowledgeSource) -> bool:
    """Whether each turn of `src` goes on from where the last one stopped, so none reads
    what an earlier turn of its listing read: a worker source whose owner's copy the sync
    keeps, whose next turn reads the resources the last one left; a tracker source of team
    or workspace items (`reads_issues`), whose streams go on from the page each was
    reading; a code host's issues, each repository's listing from its own stamp; and a
    recording source read by scope, whose walk goes on from the last user it wrote."""
    if src.kind == "recording":
        scope = recording_scope.stored_or_none(src.config)
        return scope is not None and scope.scope != "ids"
    return src.kind == "github" or worker_copied(src) or reads_issues(src)


def documents_carried(src: KnowledgeSource, *, seen: int, walked: int) -> int:
    """Of a native turn's `seen` documents, those it read where the last turn stopped, so
    no earlier turn of its walk or listing read them: every one of a source whose turns
    go on from there (`_reads_on`); of any other, those its walks read (`walked`, as
    `TurnResult.documents_walked` counts them), as a chat channel's history below where
    the last turn's walk stopped, which its channels' walk counts hold in the listing
    (`walked_documents`), or a page store workspace's pages its traversal handled first
    in its generation. A chat turn lists its channels' recent days again each time, and
    any other kind lists from the source's own stamp."""
    return seen if _reads_on(src) else min(walked, seen)


def begins_listing(src: KnowledgeSource, *, full: bool, walk_began: bool) -> bool:
    """Whether a native turn lists `src` from its start, and so begins a listing where
    none runs (`advance_native`): one that began a listing that takes many turns
    (`TurnResult.walk_began`), or a full one. A full turn of a worker source whose
    owner's copy the sync keeps reads only the resources that are due, and one of a
    tracker source of team or workspace items lists ids alone, so neither begins one:
    their listing begins with the turn that reads every selected resource, or opens the
    source's issue streams (`walk_began`)."""
    return walk_began or (full and not (worker_copied(src) or reads_issues(src)))


def listing_ended(complete: bool, kind: KindProgress) -> bool:
    """Whether a native turn ended its source's listing: it reached its end (`complete`)
    and every item its kind names (`kind_progress`) was read whole."""
    return complete and kind.items_done == kind.items_total


def listing_in_mirror(src: KnowledgeSource) -> bool:
    """Whether the sync writes `src` into its namespace's mirror, and so keeps its sync
    state beside its counts, its listing's progress among them, in the mirror's row: a
    mirrored native source, or a worker source whose owner's copy the sync keeps. Its
    namespace row holds codes and times."""
    return mirror_synced(src) or worker_copied(src)


def copies_in_mirror(src: KnowledgeSource) -> bool:
    """Whether `src`'s copies, and the records that count them, live in its namespace's
    mirror: one whose state does (`listing_in_mirror`), or a mirrored assigned source."""
    return listing_in_mirror(src) or (is_assigned(src) and src.access == MIRRORED_ACCESS)


def copies_labelled(src: KnowledgeSource) -> bool:
    """Whether `src` stores its copies in its namespace under their uploads' labels: a
    source assigned to a worker subject with namespace access. Such a label names no
    namespace but can carry a removal entry, so once the entry's rule lapses a reader of
    the namespace who does not hold it is not served the copy."""
    return is_assigned(src) and src.access == NAMESPACE_ACCESS


def counts_shown(src: KnowledgeSource) -> bool:
    """Whether what `src`'s passes counted, over every document of its namespace, may be
    shown at all: a source this build serves, or one assigned to a worker subject whose
    copies live in the namespace. Any other source's counts describe copies only some
    readers may read. A document of either can carry a removal entry, so their counts go
    only to a reader whose label scope keeps every row of the namespace
    (`app.source_passes.counts_decided`, `app.source_passes.counts_shown_to`)."""
    return served(src) or copies_labelled(src)


@dataclass(frozen=True, slots=True)
class ProgressView:
    """A source's listing progress as one reader is shown it. `scope` `admitted`: only the
    documents the reader may read, and nothing else."""

    engine: Engine
    scope: Scope = "all"
    pages_listed: int | None = None
    documents_done: int | None = None
    documents_total_estimate: int | None = None
    rate_per_hour: int | None = None
    items_done: int | None = None
    items_total: int | None = None
    listing_started_at: str = ""
    listing_ended_at: str = ""


def progress_view(
    *,
    engine: Engine,
    listing: ListingProgress | None,
    running: TurnCounts | None,
    kind: KindProgress,
    rate: int | None,
    shown: bool,
    admitted_documents: int | None,
    now: str,
) -> ProgressView:
    """What a reader is shown at `now` of a source's progress. `shown` (a source whose
    counts every reader sees): its listing, a worker
    turn still running counted as if it ended now, the rate of its passes and its kind's
    items. Otherwise only the documents the reader may read (`admitted_documents`)."""
    if not shown:
        return ProgressView(engine, scope="admitted", documents_done=admitted_documents)
    current = listing
    if running is not None:
        current = fold(listing, running, now=now, complete=False)
    return ProgressView(
        engine,
        pages_listed=current.base_pages if current is not None else None,
        documents_done=current.base_done if current is not None else None,
        documents_total_estimate=current.total_estimate if current is not None else None,
        rate_per_hour=rate,
        items_done=kind.items_done,
        items_total=kind.items_total,
        listing_started_at=current.started_at if current is not None else "",
        listing_ended_at=current.ended_at if current is not None else "",
    )


def native_counts(
    *, seen: int, changed: int, removed: int, unconverted: int, skipped: int, withheld: int
) -> dict[str, int]:
    """A native turn's record counts, from what its sync state records of it."""
    return {
        "listed": seen,
        "written": changed,
        "unchanged": max(0, seen - changed),
        "retired": removed,
        "failed": unconverted + skipped,
        "withheld": withheld,
    }


def copy_records(record: PassRecord, *, mirrored: bool, mirror: str) -> list[PassRecord]:
    """The records a pass leaves, from its `record` in its home namespace: that one alone
    for copies in the namespace; for copies in a mirror (`mirrored`), the home's with its
    codes and times alone, nothing read off the mirror's copies, and, once the turn knew
    its `mirror`, the mirror's with its counts."""
    if not mirrored:
        return [record]
    home = replace(
        record,
        listed=0,
        written=0,
        unchanged=0,
        retired=0,
        failed=0,
        withheld=0,
        total_estimate=None,
        hint_first=0,
        poll_first=0,
    )
    return [home, replace(record, namespace=mirror)] if mirror else [home]
