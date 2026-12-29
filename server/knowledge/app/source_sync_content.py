"""The turn of a Drive folder source in a content namespace under the Postgres authority: it
reads the files changed since its last turn from the store's change list, in place of the
`modifiedTime >` listing of `source_sync._turn`, and reconciles by a full listing over as
many turns as it takes (docs/architecture/content-shards.md#change-feeds). A source in any
other namespace keeps `source_sync._turn`.

The sync state keeps, beside what every folder turn keeps:

- `content_feed`: the change list's page token of each corpus the turn reads (`corpora`);
- `content_folders`: the folders the items reached when the tokens last moved;
- `content_reconcile`, while a reconciliation runs: the stamp its listing is whole to
  (`after`), when it started, whether every turn of it was whole (`whole`), and whether a
  folder moved while it ran, so another follows it (`again`).
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from server.clients import gdrive
from server.clients._checked_access import Credential
from server.core.datetimes import parse_iso_aware
from server.knowledge.app import source_gdrive_items as gdrive_items
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.sources import KnowledgeSource, home, include_in, json_object
from server.knowledge.store import sources as store
from server.settings import settings

FEED = "content_feed"
FOLDERS = "content_folders"
RECONCILE = passes.CONTENT_RECONCILE


def corpora(src: KnowledgeSource) -> list[str]:
    """The change list corpora a source's turn reads: each shared drive item's, and the
    account's own ('') unless every item is a shared drive."""
    drives = sorted({str(i["id"]) for i in src.items if i["type"] == "shared_drive"})
    own = any(i["type"] != "shared_drive" for i in src.items)
    return ["", *drives] if own else drives


def reconcile_due(src: KnowledgeSource, detail: Mapping[str, Any]) -> bool:
    """Whether a turn of `src` from the sync state `detail` starts a reconciliation: the
    change list holds no token of one of its corpora (none was taken yet, a shared drive
    item was added or is lost, or the store refused one), a full sync was asked for, or a
    full listing is due as on any other folder source (`source_sync.full_due`: a held file
    was released, or the last one is older than
    `knowledge_source_sync_full_interval_seconds`, which keeps the deletion clock within
    its bound)."""
    feed = detail.get(FEED)
    if not isinstance(feed, dict) or not set(corpora(src)) <= feed.keys():
        return True
    return bool(detail.get("full")) or sync.full_due(dict(detail))


def _running(detail: Mapping[str, Any]) -> dict[str, Any] | None:
    """The reconciliation the sync state `detail` records as running; None for none."""
    found = detail.get(RECONCILE)
    if not isinstance(found, dict):
        return None
    return {
        "after": str(found.get("after") or ""),
        "started_at": str(found.get("started_at") or ""),
        "whole": found.get("whole") is not False,
        "again": found.get("again") is True,
    }


def _begun() -> dict[str, Any]:
    started = datetime.now(UTC).replace(microsecond=0).isoformat()
    return {"after": "", "started_at": started, "whole": True, "again": False}


def _asked_since(detail: Mapping[str, Any], started_at: str) -> bool:
    """Whether a full sync (or a retry) was asked for after `started_at`."""
    asked = parse_iso_aware(detail.get("requested_at"))
    started = parse_iso_aware(started_at)
    return bool(detail.get("full")) and asked is not None and (started is None or asked > started)


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """One turn of `src`: a reconciliation's while one runs or is due, beside the change
    list, else the change list's alone. A reconciliation's first turn lists as a full turn
    until its listing is cut."""
    detail = json_object(state.get("detail", ""))
    reconciling = _running(detail)
    begins = False
    if reconciling is None and reconcile_due(src, detail):
        reconciling, begins = _begun(), True
    elif reconciling is not None and _asked_since(detail, reconciling["started_at"]):
        reconciling, begins = _begun(), True
    step = functools.partial(_step, reconciling=reconciling, begins=begins)
    full = reconciling is not None and not reconciling["after"]
    return await sync.folder_turn(src, state, run, full=full, step=step)


@dataclass
class _Feed:
    """What a turn read of the change list: each corpus's token, as stored and as read on
    to; the files it reports changed (each as a listing reads it) and removed (with the
    address it gave, '' with no file), by id; whether a token was refused; and whether a
    folder moved so that a reconciliation must start, or follow the one running."""

    tokens: dict[str, str]
    read_on: dict[str, str] = field(default_factory=dict)
    changed: dict[str, dict[str, Any]] = field(default_factory=dict)
    removed: dict[str, str] = field(default_factory=dict)
    refused: bool = False
    moved: bool = False
    # The folders the items reach as this turn walked them; None after a cut walk.
    folders: list[str] | None = None

    def note(self, change: Mapping[str, Any], listing: gdrive_items.Listing) -> None:
        """One change, in the order the list gives them: a file an item reaches joins
        `changed`, one removed, in the trash or reached by no item joins `removed`; the
        later change of a file replaces the earlier. A change to a shared drive, or to a
        file of a kind the source does not read, is neither."""
        file_id = str(change.get("fileId") or "")
        if change.get("changeType", "file") != "file" or not gdrive.valid_file_id(file_id):
            return
        f = change.get("file")
        if isinstance(f, dict) and not f.get("trashed"):
            if not listing.reads_kind(f):
                return
            if listing.reaches(file_id, f):
                self.changed[file_id] = {**f, "id": file_id}
                self.removed.pop(file_id, None)
                return
        self.removed[file_id] = sync.source_uri_of(f) if isinstance(f, dict) else ""
        self.changed.pop(file_id, None)


async def _step(
    src: KnowledgeSource,
    detail: dict[str, Any],
    _stamp: str,
    run: sync.Pass,
    t: sync.TurnResult,
    *,
    reconciling: dict[str, Any] | None,
    begins: bool,
) -> None:
    """A turn's listing, writes and retirements, as
    docs/architecture/content-shards.md#change-feeds describes them."""
    stored = detail.get(FEED)
    kept = stored if isinstance(stored, dict) and not begins else {}
    feed = _Feed({k: str(v) for k, v in kept.items() if k in corpora(src)})
    if begins:
        t.kind_state[FEED] = None
    if reconciling is not None:
        t.kind_state[RECONCILE] = reconciling

    async def lister(token: Credential) -> gdrive_items.Listing:
        taken = await _take_tokens(token, src, feed, reconciling)
        if reconciling is None:
            listing = await gdrive_items.reach(
                token, src.items, include_in(src.config), out_of_time=run.budget.exhausted
            )
        else:
            listing = await gdrive_items.list_items(
                token,
                src.items,
                include_in(src.config),
                modified_after=reconciling["after"],
                out_of_time=run.budget.exhausted,
                cap=int(settings.content_source_reconcile_query_files),
            )
        if not listing.ran_out:
            await _note_lost_items(token, src, listing, run.budget.exhausted)
        if listing.ran_out:
            return listing
        await _read(token, src, feed, listing, skip=taken)
        # A reconciliation's first span lists every file from the start: no folder to compare.
        if not feed.refused and (reconciling is None or reconciling["after"]):
            await _folders_moved(token, detail, feed, listing)
        elif not listing.walk_cut:
            feed.folders = sorted(listing.folders)
        listed = {str(f.get("id") or ""): f for f in listing.files}
        for file_id, f in feed.changed.items():
            if gdrive_items.stamp(listed.get(file_id, {})) <= gdrive_items.stamp(f):
                listed[file_id] = f
        listing.files = [f for k, f in listed.items() if k not in feed.removed]
        return listing

    listed_at = datetime.now(UTC)
    opened = await sync.open_listing(src, t, run, check_items=False, lister=lister)
    if feed.refused:
        # The changes since a token cannot be read: a new reconciliation closes the gap.
        t.kind_state[FEED] = None
        t.kind_state[RECONCILE] = None
        t.note = "; ".join([n for n in (t.note, "change list: a page token was refused") if n])
        return
    if opened is None:
        return
    token, listing, files = opened
    if reconciling is not None:
        if listing.cut_at:
            # A part of the listing: no full turn's pruning of what it did not list, nor
            # its retirements.
            t.full = False
        if not reconciling["after"] and not t.full:
            t.walk_began = True
    handled = await sync.handle_listing(
        src,
        detail,
        token,
        listing,
        files,
        run,
        t,
        listed_at=listed_at,
        every_copy=reconciling is not None,
    )
    if not (handled and _goes_on(t)):
        return  # the next turn reads the same again, its handled files unchanged
    if await _retired(src, token, listing, files, feed, reconciling, run, t):
        _move_on(t, feed, listing, reconciling)


async def _retired(
    src: KnowledgeSource,
    token: Credential,
    listing: gdrive_items.Listing,
    files: list[dict[str, Any]],
    feed: _Feed,
    reconciling: dict[str, Any] | None,
    run: sync.Pass,
    t: sync.TurnResult,
) -> bool:
    """A complete turn's retirements, of the removed files and of a reconciliation's span;
    whether each was decided, so the turn moves on. A turn kept from complete by a lost item
    retires nothing and moves on, its reconciliation no longer whole."""
    if not t.complete:
        if reconciling is not None:
            reconciling["whole"] = False
        return True
    if not await _retire_removed(src, token, listing, feed, run, t):
        return False
    if reconciling is None or t.full:
        return True
    undecided = await _retire_span(src, token, listing, files, reconciling["after"], run, t)
    return not undecided and t.complete


def _move_on(
    t: sync.TurnResult,
    feed: _Feed,
    listing: gdrive_items.Listing,
    reconciling: dict[str, Any] | None,
) -> None:
    """The sync state of a turn that handled what it read: the tokens and folders it read
    on to, and its reconciliation's next span or end. A folder that moved starts a
    reconciliation with the tokens kept, as their list has no gap; while one runs, it goes
    on, as the move came after it started, and another starts once it ends."""
    t.kind_state[FEED] = {**feed.tokens, **feed.read_on}
    t.kind_state[FOLDERS] = feed.folders
    if reconciling is None:
        if feed.moved:
            t.kind_state[RECONCILE] = _begun()
        return
    reconciling["again"] = reconciling["again"] or feed.moved
    if listing.cut_at:
        reconciling["after"] = listing.cut_at
        t.continues = True
        return
    t.kind_state[RECONCILE] = _begun() if reconciling["again"] else None
    if not t.full and reconciling["whole"] and t.complete:
        # A listing over many turns is whole from when it began (`_ends_full_listing`).
        t.kind_state["full_listed_at"] = reconciling["started_at"]


def _note_lost(listing: gdrive_items.Listing, n: int) -> None:
    """Item `n`, which the account no longer sees, on `listing` as `list_items` notes a
    shared drive it left: it lists nothing, which says nothing is absent."""
    note = f"item {n}: http_404"
    if note not in listing.notes:
        listing.notes.append(note)
    listing.lost_item = True


async def _note_lost_items(
    token: Credential,
    src: KnowledgeSource,
    listing: gdrive_items.Listing,
    out_of_time: Callable[[], bool],
) -> None:
    """The folder and shared drive items (a filter's `in` folder too) the account no
    longer sees noted lost on `listing` (`_note_lost`), so a turn retires nothing while one
    is. The checks are a full turn's (`sync._check_items`): they stop after the first batch
    in which one fails, so only that batch's lost items are noted, which is enough for the
    turn to retire nothing, and the listing runs out with the pass. A wait for mirror
    readiness raises first; any other failure of a check then raises, as a listing's does,
    a rate limit first."""
    answers = await sync._check_items(token, src.items, out_of_time)
    if answers is None:
        listing.ran_out = True
        return
    failed = [
        a
        for a in answers.values()
        if isinstance(a, BaseException) and not isinstance(a, gdrive.NotFound)
    ]
    if failed:
        raise next((e for e in failed if isinstance(e, gdrive.RateLimited)), failed[0])
    for n, answer in answers.items():
        if isinstance(answer, gdrive.NotFound):
            _note_lost(listing, n)


def _goes_on(t: sync.TurnResult) -> bool:
    """Whether a turn that handled every file it read moves its cursor and tokens: it is
    complete, or all that keeps it from being is an item the account no longer sees
    (`TurnMark.ITEM_LOST`), which retires nothing but holds back nothing else."""
    lost_only = t.marks == [sync.TurnMark.ITEM_LOST] and not t.waited
    return t.complete or (t.status == "ok" and lost_only)


async def _take_tokens(
    token: Credential, src: KnowledgeSource, feed: _Feed, reconciling: dict[str, Any] | None
) -> set[str]:
    """A token for each corpus that has none, before any listing, so the change list reads
    every change after it; the corpora it took one for. A shared drive that answers 404
    has none, and the turn notes it lost (`_note_lost_items`). A token taken after a
    reconciliation's first span leaves that reconciliation not whole: its spans so far had
    no change list of that corpus."""
    taken: set[str] = set()
    for corpus in corpora(src):
        if corpus in feed.tokens:
            continue
        try:
            feed.tokens[corpus] = await gdrive.start_page_token(token, drive_id=corpus)
        except gdrive.NotFound:
            if not corpus:
                raise
            continue
        taken.add(corpus)
        if reconciling is not None and reconciling["after"]:
            reconciling["whole"] = False
    return taken


async def _read(
    token: Credential,
    src: KnowledgeSource,
    feed: _Feed,
    listing: gdrive_items.Listing,
    *,
    skip: set[str],
) -> None:
    """Each corpus's changes from its token, an even share of the turn's changes each, so a
    busy corpus holds no other back; none from a token taken this turn (`skip`). The
    account's own corpus leaves out the files of a shared drive an item names, which that
    drive's own corpus reports. A shared drive the account no longer sees (404) is noted on
    `listing` as a listing notes it, and its token kept."""
    each = max(1, int(settings.content_source_feed_changes_per_turn) // max(1, len(feed.tokens)))
    drives = {str(i["id"]): n for n, i in enumerate(src.items) if i["type"] == "shared_drive"}
    for corpus, page_token in sorted(feed.tokens.items()):
        if corpus in skip:
            continue
        try:
            page = await gdrive.changes(token, page_token, drive_id=corpus, limit=each)
        except gdrive.PageTokenRefused:
            feed.refused = True
            return
        except gdrive.NotFound:
            if not corpus:
                raise
            _note_lost(listing, drives[corpus])
            continue
        feed.read_on[corpus] = page.token
        for change in page.changes:
            f = change.get("file")
            if not corpus and isinstance(f, dict) and str(f.get("driveId") or "") in drives:
                continue
            feed.note(change, listing)


async def _folders_moved(
    token: Credential,
    detail: Mapping[str, Any],
    feed: _Feed,
    listing: gdrive_items.Listing,
) -> None:
    """The folders the items reach now against those the tokens last moved with: a folder
    moved in keeps its files' change times, so it is listed whole and its files join the
    changes; a folder that left, or one with more files than a reconciliation's query lists,
    starts a reconciliation, or another after the running one (`_Feed.moved`). After a cut
    walk no folder is compared."""
    if listing.walk_cut:
        return
    feed.folders = sorted(listing.folders)
    before = detail.get(FOLDERS)
    if not isinstance(before, list):
        return
    known = {str(f) for f in before}
    if known - listing.folders:
        feed.moved = True
        return
    appeared = sorted(listing.folders - known)
    if not appeared:
        return
    cap = int(settings.content_source_reconcile_query_files)
    found, _ = await gdrive.list_all(
        token, appeared, listing.mime_types, prefixes=listing.prefixes, limit=cap
    )
    if len(found) > cap:
        feed.moved = True
        return
    for f in found:
        file_id = str(f.get("id") or "")
        if gdrive.valid_file_id(file_id) and file_id not in feed.removed:
            feed.changed.setdefault(file_id, f)


async def _retire_removed(
    src: KnowledgeSource,
    token: Credential,
    listing: gdrive_items.Listing,
    feed: _Feed,
    run: sync.Pass,
    t: sync.TurnResult,
) -> bool:
    """Retire the copies of the files the change list reported removed, each once its lookup
    confirms it gone; whether each was decided and the turn is still complete. A turn that
    read every copy judges those; any other reads the copies at the addresses the list gave
    and, of the files it gave none for, by id."""
    if not feed.removed:
        return True
    if t.copies is not None:
        copies = t.copies
    else:
        namespace, tag = home(src)
        at = [uri for uri in feed.removed.values() if uri]
        by_id = [file_id for file_id, uri in feed.removed.items() if not uri]
        copies = await store.revisions_at(src.org, namespace, tag, at) if at else []
        if by_id:
            copies += await store.copies_of_files(src.org, namespace, tag, by_id)
    judged = {c["source_uri"]: c for c in copies if c["file_id"] in feed.removed}
    if not judged:
        return True
    gone = functools.partial(sync.file_gone, token, listing=listing, turn=t)
    undecided = await sync.retire_absent(
        src, {}, gone, run, t, copies=list(judged.values()), mechanism_of=lambda _: "feed"
    )
    return not undecided and t.complete


async def _retire_span(
    src: KnowledgeSource,
    token: Credential,
    listing: gdrive_items.Listing,
    files: list[dict[str, Any]],
    after: str,
    run: sync.Pass,
    t: sync.TurnResult,
) -> set[str]:
    """Retire the copies whose stored revision falls in the span a reconciliation turn
    listed whole, after `after` and up to `listing.cut_at` (to the end when it is ''), and
    that it did not list, each once its lookup confirms the file gone (after a cut walk, as
    `source_sync.look_up` judges it). A copy whose revision is no stamp is judged by the
    turn that ends the reconciliation. The file ids it left undecided
    (`sync.retire_absent`)."""
    end = listing.cut_at

    def in_span(revision: str) -> bool:
        if not sync.valid_stamp(revision):
            return not end
        return revision > after and (not end or revision <= end)

    addresses = {str(f["id"]): sync.source_uri_of(f) for f in files}
    listed = {k: v for k, v in addresses.items() if v.startswith("https://")}
    span = [c for c in t.copies or [] if in_span(c.get("source_revision", ""))]
    gone = functools.partial(sync.file_gone, token, listing=listing, turn=t)
    return await sync.retire_absent(src, listed, gone, run, t, copies=span)
