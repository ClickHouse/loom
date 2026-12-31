"""The permission feed of a mirrored source in a content namespace
(docs/architecture/document-sources.md#permission-feeds). Postgres mode only: under
ClickHouse-only and Loom Lite the mirror turn asks for no feed and none of this runs. The
mirror turn reaches it through the pass's content gate (`content_sync.turn_feed`), handing
it the turn's own reads (`DriveReads`), so the sync imports no content module.

A mirror turn of such a source (`source_sync_mirror.turn`) drains its feed first (`drain`),
for at most half of what is left of the pass: it reads the feed a page at a time from the
row's cursor, applies each permission change as a head row for the same content version with
the copy's new access group, written by the namespace's writer, and moves the row on to the
page's cursor and upstream time only once the writer acknowledged every head row of the
page. A batch whose outcome is unknown, or that a writer refused, leaves the row as it was,
and the next drain reads the page again, so a revocation is never passed over. A page whose
own list reads outrun the drain's time is left unapplied too (`PageCut`); when it was the
drain's first, the row keeps half its size for the next drain (`FeedRow.page_size`), but
never less than one change for each corpus the page reads. A cursor the upstream refuses
records a gap, which admits nobody until a permissions listing that started after it
completes.

The turn's list reads are the permissions listing. Every turn takes a fresh cursor of the
feed before its list reads (`TurnFeed.before_listing`). A cycle of list reads can span
turns, and the turn that completes one starts the next (`ListsCycle.advance`), so the
cursor belongs to the turn whose start a cycle's listing row carries: the turn's state keeps
it under that start while the cycle runs (`TurnFeed.keep`), and once the listing row lands
the feed row's `t0` moves to the listing's start, a feed with a gap or no cursor resuming
from that cursor alone (`TurnFeed.listed`).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from server.clients import gdrive
from server.clients._checked_access import Credential
from server.clients._vendor import Unreachable
from server.core import content_directory
from server.knowledge.app import content_writer
from server.knowledge.app.writer_client import NamespaceMoved, OutcomeUnknown, WriterStarting
from server.knowledge.domain import access_groups, access_list
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.document_access import fresh
from server.knowledge.domain.kinds.gdrive import corpora, in_named_drive
from server.knowledge.domain.permission_feeds import DriveReads
from server.knowledge.domain.sources import KnowledgeSource, home, mirror_uri
from server.knowledge.store import permission_feeds as store
from server.knowledge.store import shard_writes
from server.knowledge.store.permission_feeds import FeedKey
from server.settings import settings

# The turn state's key for the cursor of the running cycle of list reads, under its start.
CURSOR_KEY = "lists_feed_cursor"


class FeedGap(Exception):
    """The feed cannot be read on from its cursor (the upstream refused or reset it, or it
    does not cover what the source reads now): the changes since are lost, a gap that only a
    permissions listing closes."""


class PageCut(Exception):
    """The drain's time ran out before a page's own list reads ended: nothing of the page is
    applied, and the drain ends."""


@dataclass(frozen=True)
class Page:
    """What one read of a feed found: its changes in order, the cursor to read on from, and
    the upstream time the feed is drained to once they are applied (None keeps the row's: a
    read cut at its bound says nothing of what came after the last change it holds)."""

    changes: tuple[Any, ...]
    cursor: str
    drained_to: datetime | None


class Feed(Protocol):
    async def start(self) -> str:
        """The cursor from which the feed reports the changes made from now on."""
        ...

    async def page(self, cursor: str, limit: int) -> Page:
        """The changes since `cursor`, about `limit` of them; FeedGap when the upstream
        refuses it."""
        ...


# Applies a page's changes, told whether the page may wait for a list read answered with a
# 5xx: whether the writer acknowledged every head row they need. PageCut when the drain's
# time runs out before the page's list reads end.
Apply = Callable[[Page, bool], Awaitable[bool]]


@dataclass
class Drained:
    """What a drain did: the pages it applied and moved the row past; whether the feed has
    no cursor or a gap, so that only a listing starts it again; whether it found a gap now;
    whether a page's head rows were not acknowledged, so the next drain reads it again;
    whether a page's own list reads outran the drain's time (`PageCut`), so the next drain
    reads it again from the same cursor; and the page size the row keeps for the next drain
    (0 for the setting's)."""

    pages: int = 0
    unlisted: bool = False
    gap: bool = False
    held: bool = False
    cut: bool = False
    page_size: int = 0


async def drain(
    key: FeedKey,
    feed: Feed,
    apply: Apply,
    *,
    out_of_time: Callable[[], bool],
    least: int = 1,
) -> Drained:
    """Drain `key`'s feed a page at a time while `out_of_time` says there is time: each page
    applied (`apply`, told whether it may wait for a list read answered with a 5xx) and then
    the row moved on to its cursor and upstream time in one statement (`store.advance`), so
    the row never names a position past a change whose head row was not acknowledged. Stops
    at the first page that leaves the feed at its end (a drained time), at one not
    acknowledged (`Drained.held`), at one whose own list reads outran the time
    (`Drained.cut`), and at a gap, which it records. Each page asks for the row's page size,
    or `knowledge_source_feed_changes_per_page` for none, but at least `least`, below which
    a smaller size asks the feed for the same page, and the row keeps the size the drain
    leaves (`_next_size`)."""
    row = await store.read(key)
    if row is None or not row.cursor or row.gap_at is not None:
        return Drained(unlisted=True)
    # A page waits for a list read answered with a 5xx only while the feed is drained to
    # within half the bound, so a file whose read keeps answering a 5xx cannot hold the feed
    # back until the source's evidence lapses.
    bound_s = int(settings.knowledge_source_acl_stale_seconds)
    may_wait = fresh(row.drained_to, datetime.now(UTC), bound_s // 2)
    setting = int(settings.knowledge_source_feed_changes_per_page)
    size = min(setting, max(least, row.page_size or setting))
    out = await _pages(key, feed, apply, row.cursor, size, may_wait, out_of_time)
    out.page_size = _next_size(out, size, setting, least)
    if out.page_size != row.page_size:
        await store.set_page_size(key, out.page_size)
    return out


async def _pages(
    key: FeedKey,
    feed: Feed,
    apply: Apply,
    cursor: str,
    size: int,
    may_wait: bool,
    out_of_time: Callable[[], bool],
) -> Drained:
    """The pages of `size` changes `drain` reads and applies from `cursor`."""
    out = Drained()
    while not out_of_time():
        try:
            page = await feed.page(cursor, size)
        except FeedGap:
            await store.record_gap(key, datetime.now(UTC))
            out.gap = True
            return out
        try:
            applied = await apply(page, may_wait)
        except PageCut:
            out.cut = True
            return out
        if not applied:
            out.held = True
            return out
        moved = await store.advance(
            key, read_from=cursor, cursor=page.cursor, drained_to=page.drained_to
        )
        if not moved:
            return out  # a listing reset the cursor, or a gap was recorded, meanwhile
        out.pages += 1
        cursor = page.cursor
        if page.drained_to is not None:
            return out
    return out


def _next_size(out: Drained, size: int, setting: int, least: int) -> int:
    """The page size the row keeps after a drain whose pages asked for `size`, 0 for
    `setting`: half when the drain's first page was cut, since that page did not fit a
    drain, but not below `least`; the same when a cut came after pages were applied, which
    only says the drain's time ran out; double when pages were applied with none cut."""
    if out.cut and not out.pages:
        size = max(least, size // 2)
    elif out.pages and not out.cut:
        size *= 2
    return 0 if size >= setting else size


# -- Drive ----------------------------------------------------------------------------------


@dataclass
class DriveFeed:
    """Drive's change list as a source's permission feed: the cursor is each corpus's page
    token (`corpora`). A refused token, a shared drive the account no longer sees, or a
    cursor that does not hold a token of each corpus the source reads now (an item added,
    removed or lost) is a gap."""

    token: Credential
    corpora: list[str]

    async def start(self) -> str:
        """A token of each corpus but a shared drive the account no longer sees (404): the
        cursor then lacks that corpus, which the next drain reads as a gap, while the turn's
        listing notes the lost item."""
        tokens: dict[str, str] = {}
        for corpus in self.corpora:
            try:
                tokens[corpus] = await gdrive.start_page_token(self.token, drive_id=corpus)
            except gdrive.NotFound:
                if not corpus:
                    raise
        return json.dumps(tokens, sort_keys=True)

    async def page(self, cursor: str, limit: int) -> Page:
        """Each corpus's changes from its token, with each file's permissions where Drive
        gives them: its even share of `limit`, at least 1, read until more than the share
        are in (`gdrive.changes`). Each request asks for one more than the share, at most
        1,000, so a share below 1,000 takes one request when Drive fills it, and a corpus
        gives at most twice its share and one more. The account's own corpus leaves out the
        files of a shared drive an item names, which that drive's own corpus reports."""
        tokens = _tokens(cursor)
        if tokens is None or sorted(tokens) != sorted(self.corpora):
            raise FeedGap("the feed's cursor does not hold a token of each corpus")
        read_at = datetime.now(UTC)
        each = max(1, limit // max(1, len(tokens)))
        named = {corpus for corpus in tokens if corpus}
        changes: list[dict[str, Any]] = []
        read_on: dict[str, str] = {}
        ended = True
        for corpus, page_token in sorted(tokens.items()):
            try:
                found = await gdrive.changes(
                    self.token,
                    page_token,
                    drive_id=corpus,
                    fields=gdrive.CHANGE_FIELDS_WITH_PERMISSIONS,
                    limit=each,
                    page_size=min(1000, each + 1),
                )
            except (gdrive.PageTokenRefused, gdrive.NotFound) as e:
                raise FeedGap(f"change list: {type(e).__name__}") from e
            read_on[corpus] = found.token
            ended = ended and found.ended
            changes += [c for c in found.changes if not in_named_drive(corpus, c, named)]
        cursor_on = json.dumps(read_on, sort_keys=True)
        return Page(tuple(changes), cursor_on, read_at if ended else None)


def _tokens(cursor: str) -> dict[str, str] | None:
    try:
        found = json.loads(cursor)
    except ValueError:
        return None
    if not isinstance(found, dict) or not all(isinstance(v, str) and v for v in found.values()):
        return None
    return {str(k): v for k, v in found.items()}


@dataclass(frozen=True)
class _Change:
    """One file's newest change in a page: the file as the list gave it (None when it was
    removed or is in the trash, which leaves its copy's list `unread`)."""

    file_id: str
    file: Mapping[str, Any] | None


@dataclass
class _PageReads:
    """A page's own list reads: the drain's time, and whether a 5xx past half the bound is
    still asked twice, which ends for the rest of the page at the first file asked twice in
    vain."""

    out_of_time: Callable[[], bool]
    retry: bool = True


def _changed_files(changes: Sequence[Any]) -> dict[str, _Change]:
    """The page's files, each by its newest change. A change to a shared drive itself is
    none."""
    out: dict[str, _Change] = {}
    for c in changes:
        if not isinstance(c, dict) or c.get("changeType", "file") != "file":
            continue
        file_id = str(c.get("fileId") or "")
        if not gdrive.valid_file_id(file_id):
            continue
        f = c.get("file")
        kept = f if isinstance(f, dict) and not c.get("removed") and not f.get("trashed") else None
        out[file_id] = _Change(file_id, kept)
    return out


async def apply_drive(
    src: KnowledgeSource,
    entry: content_directory.Entry,
    token: Credential,
    page: Page,
    reads: DriveReads,
    listless: set[str],
    *,
    may_wait: bool,
    out_of_time: Callable[[], bool],
) -> bool:
    """Apply a Drive page to the copies of mirrored source `src` in content namespace
    `entry`, through the mirror turn's `reads`: each changed file's copy that has a head
    takes the file's list (`_list_of`, which adds a file it read no list for to `listless`
    and raises for a read that ends the page, PageCut once `out_of_time`), as a head row for
    its live content version with the list's access group, unless its head has that group
    already. Whether the writer acknowledged every head row: a refusal, a lost lease
    (`OutcomeUnknown`) or a writer not ready answers False, and the caller moves nothing.
    Nothing of a page is submitted before every list is read: a smaller page from the same
    cursor may hold an older change of a file than this one does."""
    files = _changed_files(page.changes)
    if not files:
        return True
    addresses = await _addresses(src, files, reads)
    if not addresses:
        return True
    heads = await _live_heads(entry, list(addresses))
    source = UUID(src.source_id)
    checked_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    entries: list[cb.Entry] = []
    page_reads = _PageReads(out_of_time)
    for address, file_id in sorted(addresses.items()):
        head = heads.get(doc_address(address))
        if head is None:
            continue  # no copy on the shard yet: its first write carries the list it reads
        change = files[file_id]
        access = await _list_of(src, token, change, reads, listless, page_reads, may_wait=may_wait)
        group = access_groups.list_group(entry.ns_id, source, access)
        if bytes(head.row["access_group"]) == group.id:
            continue
        over = cb.Read(head.content_version, head.head_version)
        entries.append(
            cb.Entry(
                address,
                cb.Op.METADATA,
                over=over,
                content_version=head.content_version,
                group=group,
                head={"access_checked_at": checked_at},
            )
        )
    if not entries:
        return True
    try:
        refused = await content_writer.submit(entry, entries)
    except (OutcomeUnknown, WriterStarting, NamespaceMoved):
        return False
    return not any(refused)


async def _addresses(
    src: KnowledgeSource, files: Mapping[str, _Change], reads: DriveReads
) -> dict[str, str]:
    """The address of each file's copy, to its file id: a listed file's from its link, a
    removed one's (no link) from the copies the store holds of it."""
    out: dict[str, str] = {}
    by_id: list[str] = []
    for file_id, change in files.items():
        link = reads.address_of(dict(change.file)) if change.file is not None else ""
        if link.startswith("https://"):
            out[mirror_uri(link, src.source_id)] = file_id
        else:
            by_id.append(file_id)
    if by_id:
        namespace, tag = home(src)
        for c in await reads.copies_of(src.org, namespace, tag, by_id):
            out[str(c["source_uri"])] = str(c["file_id"])
    return out


async def _live_heads(
    entry: content_directory.Entry, addresses: Sequence[str]
) -> dict[bytes, cb.StoredHead]:
    """The current head of each address's document, read from its shard's writer service; a
    document with none is left out."""
    by_shard: dict[int, list[bytes]] = {}
    for address in addresses:
        key = doc_address(address)
        by_shard.setdefault(entry.shard_of(key), []).append(key)
    out: dict[bytes, cb.StoredHead] = {}
    for shard, keys in sorted(by_shard.items()):
        client = await content_directory.writer_client(shard)
        found = await shard_writes.heads_of(client, entry.org_id, entry.ns_id, keys)
        for key, versions in cb.by_document(found).items():
            current = cb.current(versions)
            if current is not None and current.state == "live":
                out[key] = current
    return out


async def _list_of(
    src: KnowledgeSource,
    token: Credential,
    change: _Change,
    reads: DriveReads,
    listless: set[str],
    page_reads: _PageReads,
    *,
    may_wait: bool,
) -> access_list.AccessList:
    """A changed file's list as the mirror turn reads it: from the permissions the change
    list gave with the file or, where Drive leaves them out (a shared drive's file, one the
    account may not share), from a read of them now (`_permissions`), which raises PageCut
    when the drain's time is out. `unread` for a file removed or in the trash. A file whose
    read gives no list reads as one with none (`unread`, or a connected source's owner
    alone) until a later read of its list, and `listless` gathers it: one such file stops no
    other, and one whose read keeps answering a 5xx or a list the store refuses does not
    stop the feed (a read with no answer does, at any age)."""
    if change.file is None:
        return access_list.UNREAD
    if "permissions" in change.file:
        return reads.access_of(src, change.file["permissions"])
    if page_reads.out_of_time():
        raise PageCut
    permissions = await _permissions(
        token, change.file_id, reads.pace_s, page_reads, may_wait=may_wait
    )
    if permissions is None:
        listless.add(change.file_id)
    await asyncio.sleep(reads.pace_s)
    return reads.access_of(src, permissions)


async def _permissions(
    token: Credential, file_id: str, pace_s: float, page_reads: _PageReads, *, may_wait: bool
) -> list[dict[str, Any]] | None:
    """A file's permissions read now; None when the store gives no list (a 404 or 403,
    another 4xx, a redirect, a body that is not JSON). A rate limit, a refused credential or
    a read with no answer raises, and the drain reads the page again next turn: no answer is
    the store's state, not the file's, so it ends the page at once whatever the feed's age.
    A 5xx raises too while the page `may_wait`; past that it is asked once more after the
    pace while the page still asks twice (`_PageReads.retry`), and a 5xx at the last ask
    gives no list and leaves the rest of the page asking once."""
    for attempt in range(2 if page_reads.retry else 1):
        if attempt:
            await asyncio.sleep(pace_s)
        try:
            return await gdrive.file_permissions(token, file_id)
        except (gdrive.RateLimited, gdrive.CredentialRefused, Unreachable):
            raise
        except gdrive.VendorError as e:
            if e.status < 500:
                return None
            if may_wait:
                raise
    page_reads.retry = False
    return None


# -- the mirror turn ------------------------------------------------------------------------


@dataclass
class TurnFeed:
    """A feed source's part of a mirror turn (`source_sync.ListingFeed`): its feed row's
    key, the source mirrored into its namespace, the turn's own reads and its start, the
    cursor the turn took before its list reads ('' when it took none), the start and the
    cursor of the running cycle of list reads as the turn's state keeps them, and what the
    turn notes."""

    key: FeedKey
    src: KnowledgeSource
    reads: DriveReads
    started: datetime
    taken: str = ""
    cycle: tuple[str, str] = ("", "")
    notes: list[str] = field(default_factory=list)

    async def before_listing(
        self, token: Credential, detail: Mapping[str, Any], out_of_time: Callable[[], bool]
    ) -> None:
        """Before the listing's first page: the feed drained while `out_of_time` lets it
        (`drain_drive`), then a cursor taken, so every change made from before this turn's
        list reads on is drained after them. A cursor not taken is noted, and the listing
        goes on."""
        feed = await drain_drive(self, token, out_of_time)
        kept = detail.get(CURSOR_KEY)
        if isinstance(kept, dict):
            self.cycle = (str(kept.get("since") or ""), str(kept.get("cursor") or ""))
        try:
            self.taken = await feed.start()
        except gdrive.VendorError as e:
            self.notes.append(f"permission feed: no cursor taken ({type(e).__name__})")

    def cursor_of(self, since: str) -> str:
        """The cursor taken before the list reads of the turn that started at `since`: this
        turn's, or the running cycle's; '' for any other start, such as a cycle that began
        before its mirror was a content namespace."""
        if since == self.started.isoformat():
            return self.taken
        return self.cycle[1] if since and since == self.cycle[0] else ""

    async def listed(self, started_at: datetime) -> None:
        """A listing row with start `started_at` landed: the feed row's `t0` moves to it, a
        feed with a gap or no cursor resuming from the cursor of the turn that started it
        (`store.listed`)."""
        cursor = self.cursor_of(started_at.isoformat())
        await store.listed(self.key, started_at=started_at, cursor=cursor)

    def keep(self, kind_state: dict[str, Any]) -> None:
        """The turn's state keeps the cursor of the cycle of list reads the next turn goes
        on with, under the cycle's start (`lists_since`): this turn's cursor when the cycle
        began in this turn, a wrap included, and none once no cycle runs. A turn that left
        the cycle as it was leaves its cursor too."""
        if "lists_since" not in kind_state:
            return
        since = str(kind_state["lists_since"] or "")
        cursor = self.cursor_of(since)
        kind_state[CURSOR_KEY] = {"since": since, "cursor": cursor} if cursor else {}


async def turn_feed(
    src: KnowledgeSource, mirror: str, reads: DriveReads, started: datetime
) -> TurnFeed | None:
    """The feed part of a mirror turn of `src` into `mirror` that started at `started`, for
    a source whose kind keeps its permission evidence in a feed, which the turn asks for
    only under the Postgres authority (`source_sync_mirror._feed_of`): None unless the
    mirror is a content namespace (one Postgres statement)."""
    if (src.org, mirror) not in await content_directory.placed([(src.org, mirror)]):
        return None
    key = FeedKey(src.org, mirror, src.source_id)
    return TurnFeed(key, replace(src, mirror=mirror), reads, started)


async def drain_drive(
    turn: TurnFeed, token: Credential, out_of_time: Callable[[], bool]
) -> DriveFeed:
    """Drain the turn's Drive feed (`drain`) while the turn has time; the feed, for the
    listing's cursor. A failed read or write is noted and leaves the row as it was, and the
    turn's listing goes on; a first page cut by the drain's time, which halves the row's
    page size down to one change for each corpus, and the changed files read as having no
    list are noted too."""
    feed = DriveFeed(token, corpora(turn.src.items))
    listless: set[str] = set()
    try:
        entry = await content_directory.read_for_write(turn.src.org, turn.key.namespace)

        async def apply(page: Page, may_wait: bool) -> bool:
            return await apply_drive(
                turn.src,
                entry,
                token,
                page,
                turn.reads,
                listless,
                may_wait=may_wait,
                out_of_time=out_of_time,
            )

        # A page below one change for each corpus still asks each corpus for one.
        found = await drain(turn.key, feed, apply, out_of_time=out_of_time, least=len(feed.corpora))
    except Exception as e:  # noqa: BLE001 — a failed drain must not hold back the listing
        turn.notes.append(f"permission feed: not drained ({type(e).__name__})")
        found = Drained()
    if found.cut and not found.pages:
        size = found.page_size or int(settings.knowledge_source_feed_changes_per_page)
        turn.notes.append(
            "permission feed: a page's list reads did not fit the drain's time; "
            f"the next page asks for {size} changes"
        )
    if listless:
        turn.notes.append(
            f"permission feed: changed files the store gave no list for: {len(listless)}"
        )
    if found.gap:
        turn.notes.append("permission feed: a gap; mirrored reads wait for a listing")
    elif found.held:
        turn.notes.append("permission feed: a page's head rows were not acknowledged")
    return feed


__all__ = [
    "CURSOR_KEY",
    "DriveFeed",
    "Drained",
    "Feed",
    "FeedGap",
    "Page",
    "PageCut",
    "TurnFeed",
    "apply_drive",
    "drain",
    "drain_drive",
    "turn_feed",
]
