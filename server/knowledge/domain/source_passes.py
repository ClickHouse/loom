"""Pass records and listing progress of document sources: what one ingestion pass of a
source did, and how far the source's current listing has come. Pure: no I/O.

Every pass of every engine leaves one record per copy namespace (`PassRecord`): the
source's home namespace and, for a source whose copies live in its namespace's mirror
(`copies_in_mirror`), the mirror too, which alone holds the counts read off the mirror's
copies (`copy_records`). A source's sync state keeps its current listing's progress
beside the full-listing time (`ListingProgress`, under `LISTING`): in its namespace row,
or in its mirror row for a mirrored native source and a worker source whose owner's copy
the sync keeps (`listing_in_mirror`). Each turn that ends adds what it did (`advance`),
so the figures only rise across the turns of one listing, and the first turn after a
listing ended starts the next. `progress_view` decides what a reader is shown of it: a
source whose counts not every reader of its namespace may see (`counts_shown`) shows
them only the documents they may read."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from server.knowledge.domain.assigned_source import (
    PUSH_READER,
    TABLE_READER,
    AssignedSourceRefused,
    decode_assigned_source,
)
from server.knowledge.domain.mcp_worker_source import worker_copied
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    is_assigned,
    is_worker_source,
    item_key,
    mirror_synced,
    served,
)

Engine = Literal["native", "worker", "mapped", "table", "push", "crawl"]
Trigger = Literal["schedule", "request", "hint", "qualify", "full"]
Status = Literal["ok", "partial", "failed", "held"]
Scope = Literal["all", "admitted"]

# The worker readers that read an upstream through an approved mapping.
MAPPED_READERS = frozenset({"mcp_mapped", "http_mapped"})
# The sync state's keys: the current listing's progress, and of the worker turn its
# commits name, when it was claimed and the estimate its listing sent.
LISTING = "listing"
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
    `actor` is the sync actor that ran it; the counts are documents."""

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
        "withheld": sum(
            n.get(k, 0) for k in ("over_cap", "access_missing", "acl_stale", "withheld_n1")
        ),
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
    worker that counts none); the listing's estimate of its documents; the worker turn
    whose counts the base holds ('' for a native source); and the most documents one
    native turn listed of those each turn lists again, which the base holds once."""

    started_at: str
    ended_at: str = ""
    base_pages: int | None = 0
    base_done: int = 0
    total_estimate: int | None = None
    turn: str = ""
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
            turn=_text(raw.get("turn")),
            relisted=_number(raw.get("relisted")),
        )

    def stored(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "base_pages": self.base_pages,
            "base_done": self.base_done,
            "total_estimate": self.total_estimate,
            "turn": self.turn,
            "relisted": self.relisted,
        }


def advance(
    prev: ListingProgress | None,
    *,
    started: str,
    now: str,
    pages: int | None,
    done: int,
    complete: bool,
    total_estimate: int | None,
    turn: str = "",
) -> ListingProgress:
    """The listing once a turn that started at `started` ended at `now`: `prev` going on,
    or a new listing when there is none or `prev` ended. The turn's `pages` and `done`
    documents join the base, and pages it did not count (None) leave the listing's
    unknown; the listing ends at `now` when the turn reached its end (`complete`); an
    estimate the turn sent replaces the listing's, which it keeps otherwise. `turn` names
    a worker turn, so its counts are not added twice."""
    base = prev if prev is not None and not prev.ended_at else ListingProgress(started)
    return ListingProgress(
        started_at=base.started_at,
        ended_at=now if complete else "",
        base_pages=None if base.base_pages is None or pages is None else base.base_pages + pages,
        base_done=base.base_done + done,
        total_estimate=base.total_estimate if total_estimate is None else total_estimate,
        turn=turn,
        relisted=base.relisted,
    )


def advance_native(
    prev: ListingProgress | None,
    *,
    started: str,
    now: str,
    seen: int,
    carried: int,
    complete: bool,
    walked: int | None = None,
) -> ListingProgress:
    """`advance` for a native turn that saw `seen` documents, `carried` of them read where
    the last turn stopped (`documents_carried`), which the listing adds. The rest each
    turn lists again from the same start, so the listing holds the most of them one of
    its turns saw. A chat source's listing holds, in place of what its turns carried, the
    documents its channels' walks counted (`walked`, `walked_documents`), never fewer than
    it held: a walk that starts again inside the listing counts its channel's history
    once. No native kind counts its listing's pages or estimates its documents."""
    current = prev if prev is not None and not prev.ended_at else None
    most = current.relisted if current is not None else 0
    # What the listing holds past the documents its turns list again.
    held = max(0, current.base_done - most) if current is not None else 0
    held = held + carried if walked is None else max(held, walked)
    relisted = max(most, seen - carried)
    listing = advance(
        prev,
        started=started,
        now=now,
        pages=None,
        done=0,
        complete=complete,
        total_estimate=None,
    )
    return replace(listing, base_done=held + relisted, relisted=relisted)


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
    """The worker turn whose commits a sync state `detail` holds, unless its listing holds
    its counts already; None without one."""
    turn = _text(detail.get("turn"))
    listing = ListingProgress.of(detail)
    if not turn or (listing is not None and listing.turn == turn):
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
    folded in by its last commit, so a state that names one whose counts its listing does
    not hold was written by a build that keeps no listing."""
    return None if detail.get("turn_done") is True else turn_counts(detail)


def fold(
    prev: ListingProgress | None, turn: TurnCounts, *, now: str, complete: bool
) -> ListingProgress:
    """The listing once the worker `turn` ended at `now`, `complete` when its listing
    reached its end."""
    return advance(
        prev,
        started=turn.started_at or now,
        now=now,
        pages=turn.pages,
        done=turn.done,
        complete=complete,
        total_estimate=turn.total_estimate,
        turn=turn.turn,
    )


def lapsed(detail: Mapping[str, Any], *, now: str) -> tuple[TurnCounts, ListingProgress] | None:
    """The worker turn a sync state `detail` names that never sent its last commit, with
    the listing once its counts are folded in as of `now`; None when the last turn ended,
    or its counts are already in the listing. Asked only once a new turn holds the lease,
    so the turn it names commits nothing more."""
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
    """The entries of the channels a chat source's walks read, from its sync state
    `detail`: those its last check read `ok`, as the walks and the end of its full listing
    (`full_listed_at`) take them, that a channel item or its follow item reads."""
    channels = detail.get("slack_channels")
    if not isinstance(channels, Mapping):
        return []
    return [
        e
        for e in channels.values()
        if isinstance(e, Mapping)
        and e.get("status", "ok") == "ok"
        and _text(e.get("follow")) in ("", "reading")
    ]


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


# Each native kind's own progress signal; a kind without one shows its documents alone.
PROGRESS_SIGNALS: Mapping[str, Callable[[Mapping[str, Any], KnowledgeSource], KindProgress]] = {
    "slack": _chat,
    "notion": _listed_roots("page", "database"),
    "linear": _listed_roots("project"),
}


def kind_progress(src: KnowledgeSource, detail: Mapping[str, Any]) -> KindProgress:
    signal = PROGRESS_SIGNALS.get(src.kind)
    return signal(detail, src) if signal is not None else KindProgress()


def documents_carried(src: KnowledgeSource, *, seen: int, walked: int) -> int:
    """Of a native turn's `seen` documents, those it read where the last turn stopped, so
    no earlier turn of its walk or listing read them: every one of a worker source whose
    owner's copy the sync keeps, whose next turn reads the resources the last one left; of
    any other, those its walks read (`walked`), as a chat channel's history below where the
    last turn's walk stopped, which its channels' walk counts hold in the listing
    (`walked_documents`). A chat turn lists its channels' recent days again each time, and
    any other kind lists from the source's own stamp."""
    return seen if worker_copied(src) else min(walked, seen)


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


def counts_shown(src: KnowledgeSource) -> bool:
    """Whether every reader of `src`'s namespace may see what its passes counted: a source
    this build serves, or one assigned to a worker subject whose copies live in the
    namespace. Any other source's counts describe copies only some readers may read."""
    return served(src) or (is_assigned(src) and src.access == NAMESPACE_ACCESS)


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
    counts every reader sees, or any source to a platform admin): its listing, a worker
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
    )
    return [home, replace(record, namespace=mirror)] if mirror else [home]
