"""A page store source's permission-path reads. What a shared integration exposes, which a
person acknowledges before its copies are read collection-wide: a stored source's from its
sync state (`exposure`), and a source being added's from a preview of the search
(`preview`). And the listing of one person's own account, which observed access reads
items through (`list_for`, `lookup`, `private_to_one`, `fetch`), bound for one observed
source as its listing adapter (`PageStoreListing`, `listing`).

Every request goes through `server.clients.notion` under the caller's upstream draw scope,
so a listing's draws count against the credential the caller opened the scope for. Nothing
here writes: a fetched page is composed as the sync composes its copy and handed back.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, Final, Literal

from server.clients import notion
from server.clients._checked_access import CheckedAccess, Credential
from server.core.datetimes import parse_iso_aware, utc_now
from server.core.upstream_budget import Declared
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_notion as pages
from server.knowledge.domain import observed, source_links
from server.knowledge.domain.kinds import Exposure, ExposureRoot, ListedItem
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.sources import KnowledgeSource, home, item_ids, json_object
from server.knowledge.store import sources as store

# Search pages one preview reads at most, a hundred objects each: about seven seconds at
# the store's pace.
EXPOSURE_PREVIEW_PAGES: Final = 20  # not a setting: a bound on one dry run's requests
# Roots one exposure titles by a read at most, a request each, the largest first: about
# seven seconds at the store's pace.
EXPOSURE_TITLE_READS: Final = 20  # not a setting: a bound on one exposure's requests
# The items the search answers a request: its largest page.
SEARCH_PAGE_SIZE: Final = 100  # not a setting: the store's own bound

_Read = Callable[[Credential, str], Awaitable[dict[str, Any]]]
# The read that answers a root of each kind with its title.
_TITLE_READS: Final[Mapping[str, _Read]] = {
    "page": notion.page,
    "database": notion.database,
    "data_source": notion.data_source,
}


class NoText(notion.VendorError):
    """A page that holds no text, of which the sync writes no copy: an answer about the
    page, not a failed request."""


async def exposure(src: KnowledgeSource, credential: Credential) -> Exposure:
    """What a stored source exposes: a workspace source's roots and the pages under each
    as its sync state tells (`kinds.notion.exposure_from_state`), else the pages and
    databases it names. A page root is titled as its stored copy; a data source or a
    database as the store answers it under `credential`, the first EXPOSURE_TITLE_READS of
    them. A root with no copy the caller's label scope admits, past that bound, or that the
    store answers not found or refused (one a state still holds until the sync next opens
    it) stays untitled."""
    if not kind.reads_workspace(src.items):
        found = kind.items_exposure(src.items)
    else:
        states = await store.read_states(
            src.org, src.namespace, {src.name: src.source_id}, maps=True
        )
        found = kind.exposure_from_state(json_object(states.get(src.name, {}).get("detail", "")))
    titles = await store.copy_titles(
        src.org, *home(src), [r.id for r in found.roots if r.kind == "page"]
    )
    titles |= await _read_titles(credential, (r for r in found.roots if r.kind != "page"))
    return found.titled(titles)


async def _read_titles(credential: Credential, roots: Iterable[ExposureRoot]) -> dict[str, str]:
    """The titles of the first EXPOSURE_TITLE_READS of `roots`, as the store answers each
    under `credential`; a root it answers not found or refused is left out (`_read`)."""
    titles: dict[str, str] = {}
    for root in islice(roots, EXPOSURE_TITLE_READS):
        if (obj := await _read(credential, _TITLE_READS[root.kind], root.id)) is not None:
            titles[root.id] = notion.title_of(obj)
    return titles


async def preview(items: Sequence[Mapping[str, Any]], credential: Credential) -> Exposure:
    """What a source of `items` being added would expose, before anything is read into it:
    for a workspace source, the search's data sources, then its pages, at most
    EXPOSURE_PREVIEW_PAGES result pages in all and titled as the search answers them. A
    root is an object at the workspace's top, and a page whose parents the preview did
    not reach counts under none. What the source's exclusions keep out, and what sits
    under it, counts nowhere, judged on what the search answers: a creator exclusion
    keeps out only an object answered whole, since a partial one carries no creator and
    the preview reads no page for it, so the counts may hold pages it keeps out. Complete
    once both searches ended inside the bound with no result page the store says left
    results out; the reading goes on past such a page, so the counts hold what the bound
    let in. A source that names its pages and databases exposes those
    (`kinds.notion.items_exposure`), the first EXPOSURE_TITLE_READS titled as the store
    answers them under `credential`."""
    listed = [dict(i) for i in items]
    if not kind.reads_workspace(listed):
        named = kind.items_exposure(listed)
        return named.titled(await _read_titles(credential, named.roots))
    ex = kind.Exclusions.of(listed)
    placed: dict[str, dict[str, str]] = {"page": {}, "data_source": {}}
    excluded: set[str] = set()
    titles: dict[str, str] = {}
    left = EXPOSURE_PREVIEW_PAGES
    whole = True
    object_types: tuple[Literal["data_source", "page"], ...] = ("data_source", "page")
    for object_type in object_types:
        cursor = ""
        while True:
            if not left:
                whole = False
                break
            left -= 1
            found = await notion.search(credential, object_type=object_type, cursor=cursor)
            whole = whole and not found.incomplete
            for obj in found.results:
                object_id = str(obj.get("id") or "")
                if not notion.valid_id(object_id) or kind.is_gone(obj):
                    continue
                # A partial object, with no creator, is kept out by its data source alone.
                if kind.excluded(obj, ex):
                    excluded.add(object_id)
                    continue
                parent = obj.get("database_parent" if object_type == "data_source" else "parent")
                where, holder = kind.parent_of(parent)
                # '-', held by nothing the preview reads, for a parent of no known form.
                placed[object_type][object_id] = "" if where == "workspace" else holder or "-"
                titles[object_id] = notion.title_of(obj)
            if not (cursor := found.next_cursor):
                break
    tree = kind.exposure_tree(
        placed["page"], placed["data_source"], complete=whole, excluded=excluded
    )
    return tree.titled(titles)


def page_id_of(address: str) -> str | None:
    """The page `address` names, in the dashed form the client takes: a page's link with
    or without its title, or a page opened beside its database; None for any other
    address (another host's, a database view's, no link)."""
    [link] = source_links.parse_links([address])
    if link.kind != "notion" or link.item.get("type") != "page":
        return None
    return str(link.item["id"])


async def list_for(
    presenter_conn: Credential, *, keep: Callable[[Mapping[str, Any]], bool] | None = None
) -> AsyncIterator[ListedItem]:
    """Every page a person's own account opens, as the search lists them to it, a hundred
    a request: each page's address as the sync writes it, and its last edit; with `keep`,
    only the pages it keeps, judged on the page as the search answers it (a source's
    scope and exclusions). A page the search answers without its link is read for it. A
    data source is never listed: its rows are pages, and only pages are stored. A page in
    the trash or archived, or at an address `lookup` cannot read, is left out. A failed
    request raises, and so does a result page the store says left results out
    (`notion.VendorError`).

    The search lists the latest edit first, so a page edited while the listing reads moves
    ahead of where it stands: once the search ends, it is read again from its head back to
    the listing's start, less the settle margin (`source_sync_notion.SETTLE_S`), and a
    page listed twice is yielded once. A listing that ends has listed every page the
    account opened throughout, but one edited again while that last round reads, which
    the next listing lists."""
    began = utc_now() - timedelta(seconds=pages.SETTLE_S)
    yielded: set[str] = set()
    for edited_from in (None, began):
        async for listed in _searched(presenter_conn, edited_from):
            page_id = str(listed.get("id") or "")
            if page_id in yielded:
                continue
            page = (
                listed if listed.get("url") else await _read(presenter_conn, notion.page, page_id)
            )
            if page is None or kind.is_gone(page) or (keep is not None and not keep(page)):
                continue
            item = pages.page_item(page)
            address = sync.source_uri_of(item)
            if page_id_of(address) is not None:
                yielded.add(page_id)
                yield ListedItem(address, parse_iso_aware(item["modifiedTime"]))


async def _searched(
    presenter_conn: Credential, edited_from: datetime | None
) -> AsyncIterator[dict[str, Any]]:
    """The pages the search lists to a person's own account, the latest edit first, a
    hundred a request: every one, or with `edited_from`, up to the first edited before it
    (a page the search answers with no edit is listed). A result page the store says left
    results out raises (`notion.VendorError`), as a failed request does."""
    cursor = ""
    while True:
        found = await notion.search(presenter_conn, object_type="page", cursor=cursor)
        if found.incomplete:
            raise notion.VendorError("search page: incomplete")
        for listed in found.results:
            edited = parse_iso_aware(listed.get("last_edited_time"))
            if edited_from is not None and edited is not None and edited < edited_from:
                return
            yield listed
        if not (cursor := found.next_cursor):
            return


async def _read(credential: Credential, read: _Read, object_id: str) -> dict[str, Any] | None:
    """The object as `credential` reads it; None for no id, and when the store answers it
    not found or refused (403), which it answers alike for an object this credential may
    not open and one that is gone. A refused credential (401), a rate limit or a failure
    raises."""
    if not notion.valid_id(object_id):
        return None
    try:
        return await read(credential, object_id)
    except notion.NotFound:
        return None
    except notion.CredentialRefused as e:
        if e.status != 403:
            raise
        return None


async def _open_page(presenter_conn: Credential, page_id: str) -> dict[str, Any] | None:
    """The page as a person's own account opens it now (`_read`); None as well for one in
    the trash or archived."""
    page = await _read(presenter_conn, notion.page, page_id)
    return None if kind.is_gone(page) else page


async def lookup(presenter_conn: Credential, address: str) -> bool:
    """Whether a person's own account opens the page at `address` now: the store answers
    it, neither in the trash nor archived. A page it answers not found or refused is one
    they cannot open, gone or not (`_read`): it says nothing of the item itself. An
    address of no page answers False with no request."""
    page_id = page_id_of(address)
    return page_id is not None and await _open_page(presenter_conn, page_id) is not None


def private_to_one(item: ListedItem) -> bool | None:
    """Whether only the one person who lists `item` may open it: unknown, since the store
    reports no page's sharing to a person's account."""
    return None


async def fetch(presenter_conn: Credential, address: str) -> observed.Fetched:
    """The page at `address`, read through a person's own account and composed as the
    sync composes its copy (`kinds.notion.page_document`), unwritten, with the blocks it
    left out by type, as the sync counts them for its copy. Nothing it shows of other
    pages is read (`source_sync_notion.read_blocks` without `other_pages`): the copy is
    stored for every presenter of the page, and another page may be one only this person
    opens. Every synced copy on it is left out unread, as one whose original cannot be
    read, and every page and database mention in its blocks and properties reads with no
    title (`kinds.notion.leave_out_mentions`), each counted as a `mention` left out.
    ValueError for an address of no page, before any request. A page `lookup` answers
    False for raises `notion.NotFound`, and one the sync writes no copy of
    (`source_sync_notion.unwritten`) `notion.TooLarge` past the size bound, else
    `NoText`; the client's other errors raise as they are."""
    page_id = page_id_of(address)
    if page_id is None:
        raise ValueError("not a page address")
    page = await _open_page(presenter_conn, page_id)
    if page is None:
        raise notion.NotFound(f"page {page_id}: not open", status=404)
    mentions = kind.leave_out_mentions(page.get("properties"))  # its title and leading lines
    item = pages.page_item(page)
    read = await pages.read_blocks(presenter_conn, page_id, other_pages=False)
    uri = sync.source_uri_of(item)
    doc = kind.page_document(item, read.blocks, read.markdown, read.spans, uri=uri)
    if reason := pages.unwritten(doc):
        error = notion.TooLarge if reason == "too_large" else NoText
        raise error(f"page {page_id}: {reason}")
    left_out = dict(read.skipped)
    if mentions:
        left_out[pages.MENTION_SKIPPED] = left_out.get(pages.MENTION_SKIPPED, 0) + mentions
    return observed.Fetched(doc, left_out)


@dataclass(frozen=True, slots=True)
class PageStoreListing:
    """The listing functions above bound for one observed source
    (`observed.ListingAdapter`): its scope and exclusions applied to each page as the
    search answers it (`keep`), the store's errors read as the listing pass takes them
    (`failure_of`), a copy read too soon after its revision read again (`refetch`), and
    the store's published rate."""

    complete_enumeration: bool
    keep: Callable[[Mapping[str, Any]], bool]
    page_size: int = SEARCH_PAGE_SIZE
    documented: Declared = notion.DOCUMENTED

    def list_for(self, presenter_conn: CheckedAccess) -> AsyncIterator[ListedItem]:
        return list_for(presenter_conn, keep=self.keep)

    async def lookup(self, presenter_conn: CheckedAccess, address: str) -> bool:
        return await lookup(presenter_conn, address)

    def private_to_one(self, item: ListedItem) -> bool | None:
        return private_to_one(item)

    async def fetch(self, presenter_conn: CheckedAccess, address: str) -> observed.Fetched:
        return await fetch(presenter_conn, address)

    @staticmethod
    def failure_of(error: Exception) -> observed.FetchFailure | None:
        """How a failed `fetch` reads: a page with no text or past the size bound, or one
        the store refused, is given up on its revision; a rate limit or a refused
        credential sends no later request through the account in the pass, and the page
        waits, as it does on any other failure of the store. None for an error that is
        not the store's."""
        if isinstance(error, NoText):
            return observed.FetchFailure("no_text", final=True)
        if isinstance(error, notion.TooLarge):
            return observed.FetchFailure("too_large", final=True)
        if not isinstance(error, notion.VendorError):
            return None
        reason, message = sync.vendor_reason(error), sync.client_error(error)
        if notion.ends_turn(error):
            return observed.FetchFailure(reason, account_done=True, error=message)
        return observed.FetchFailure(reason, final=error.refused, error=message)

    @staticmethod
    def refetch(prior: Mapping[str, str], revision: str) -> bool:
        """Whether a stored copy at `revision` is read again all the same: it was read
        within `source_sync_notion.SETTLE_S` of that revision, whose stamp is coarser
        than the store's edits, so a later edit may share it (`settled`), as the sync
        judges a page it lists."""
        return not pages.settled(revision, prior.get("read_at", ""))

    def item_id(self, address: str) -> str | None:
        return page_id_of(address)


def listing(src: KnowledgeSource, *, complete_enumeration: bool) -> PageStoreListing:
    """The observed `src`'s listing adapter: its pages as its items scope them
    (`_scope`)."""
    return PageStoreListing(complete_enumeration=complete_enumeration, keep=_scope(src.items))


def _scope(items: Sequence[Mapping[str, Any]]) -> Callable[[Mapping[str, Any]], bool]:
    """Whether a page the search answers is in a source of `items`: never one its
    exclusions keep out (`kinds.notion.excluded`); every other one for a source that reads
    the workspace; else a page it names, or one whose parent is a page, database or data
    source it names, since the search reports no deeper ancestry."""
    listed = [dict(i) for i in items]
    ex = kind.Exclusions.of(listed)
    workspace = kind.reads_workspace(listed)
    named = frozenset(i for item_type in ("page", "database") for i in item_ids(listed, item_type))

    def keep(page: Mapping[str, Any]) -> bool:
        if kind.excluded(page, ex):
            return False
        if workspace:
            return True
        held = {str(page.get("id") or "")}
        parent = page.get("parent")
        if isinstance(parent, Mapping):
            held |= {str(parent.get(k) or "") for k in ("page_id", "database_id", "data_source_id")}
        return bool(held & named)

    return keep


__all__ = [
    "EXPOSURE_PREVIEW_PAGES",
    "EXPOSURE_TITLE_READS",
    "SEARCH_PAGE_SIZE",
    "NoText",
    "PageStoreListing",
    "exposure",
    "fetch",
    "list_for",
    "listing",
    "lookup",
    "page_id_of",
    "preview",
    "private_to_one",
]
