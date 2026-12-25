"""A page store source's permission-path reads. What a shared integration exposes, which a
person acknowledges before its copies are read collection-wide: a stored source's from its
sync state (`exposure`), and a source being added's from a preview of the search
(`preview`). And the listing of one person's own account, which observed access reads
items through (`list_for`, `lookup`, `private_to_one`, `fetch`).

Every request goes through `server.clients.notion` under the caller's upstream draw scope,
so a listing's draws count against the credential the caller opened the scope for. Nothing
here writes: a fetched page is composed as the sync composes its copy and handed back.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, Final, Literal

from server.clients import notion
from server.clients._checked_access import Credential
from server.core.datetimes import parse_iso_aware
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_notion as pages
from server.knowledge.domain import source_links
from server.knowledge.domain.kinds import Exposure, ListedItem, NativeDocument
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.sources import KnowledgeSource, home, json_object
from server.knowledge.store import sources as store

# Search pages one preview reads at most, a hundred objects each: about seven seconds at
# the store's pace.
EXPOSURE_PREVIEW_PAGES: Final = 20  # not a setting: a bound on one dry run's requests


async def exposure(src: KnowledgeSource, credential: Credential) -> Exposure:
    """What a stored source exposes: a workspace source's roots and the pages under each
    as its sync state tells (`kinds.notion.exposure_from_state`), else the pages and
    databases it names. A page root is titled as its stored copy, a data source as the
    store answers it under `credential`; a root with neither stays untitled."""
    if not kind.reads_workspace(src.items):
        found = kind.items_exposure(src.items)
    else:
        states = await store.read_states(
            src.org, src.namespace, {src.name: src.source_id}, maps=True
        )
        found = kind.exposure_from_state(json_object(states.get(src.name, {}).get("detail", "")))
    titles = await store.copy_titles(src.org, *home(src), [r.id for r in found.roots])
    for root in found.roots:
        if root.kind == "data_source":
            titles[root.id] = notion.title_of(await notion.data_source(credential, root.id))
    return found.titled(titles)


async def preview(items: Sequence[Mapping[str, Any]], credential: Credential) -> Exposure:
    """What a source of `items` being added would expose, before anything is read into it:
    for a workspace source, the search's data sources, then its pages, at most
    EXPOSURE_PREVIEW_PAGES result pages in all and titled as the search answers them. A
    root is an object at the workspace's top, and a page whose parents the preview did
    not reach counts under none. What the source's exclusions keep out, and what sits
    under it, counts nowhere. Complete once both searches ended inside the bound. A source
    that names its pages and databases exposes those (`kinds.notion.items_exposure`)."""
    listed = [dict(i) for i in items]
    if not kind.reads_workspace(listed):
        return kind.items_exposure(listed)
    ex = kind.Exclusions.of(listed)
    placed: dict[str, dict[str, str]] = {"page": {}, "data_source": {}}
    excluded: set[str] = set()
    titles: dict[str, str] = {}
    left = EXPOSURE_PREVIEW_PAGES
    whole = True
    object_types: tuple[Literal["data_source", "page"], ...] = ("data_source", "page")
    for object_type in object_types:
        cursor = ""
        while whole:
            if not left:
                whole = False
                break
            left -= 1
            found = await notion.search(credential, object_type=object_type, cursor=cursor)
            for obj in found.results:
                object_id = str(obj.get("id") or "")
                if not notion.valid_id(object_id) or obj.get("in_trash"):
                    continue
                if kind.excluded(obj, ex):
                    excluded.add(object_id)
                    continue
                parent = obj.get("database_parent" if object_type == "data_source" else "parent")
                placed[object_type][object_id] = kind.place_of(parent)
                titles[object_id] = notion.title_of(obj)
            if not (cursor := found.next_cursor):
                break
    tree = kind.exposure_tree(
        placed["page"], placed["data_source"], complete=whole, excluded=excluded
    )
    return tree.titled(titles)


def _page_id(address: str) -> str | None:
    """The page `address` names, in the dashed form the client takes: a page's link with
    or without its title, or a page opened beside its database; None for any other
    address (another host's, a database view's, no link)."""
    [link] = source_links.parse_links([address])
    if link.kind != "notion" or link.item.get("type") != "page":
        return None
    return str(link.item["id"])


async def list_for(presenter_conn: Credential) -> AsyncIterator[ListedItem]:
    """Every page a person's own account opens, as the search lists them to it, a hundred
    a request: each page's address as the sync writes it, and its last edit. A page the
    search answers without its link is read for it. A data source is never listed: its
    rows are pages, and only pages are stored. A page in the trash, or at an address
    `lookup` cannot read, is left out. A failed request raises, so a listing that ends has
    listed everything the search answered."""
    cursor = ""
    while True:
        found = await notion.search(presenter_conn, object_type="page", cursor=cursor)
        for listed in found.results:
            partial = not listed.get("url")
            page = await _page(presenter_conn, str(listed.get("id") or "")) if partial else listed
            if page is None or page.get("in_trash"):
                continue
            item = pages.page_item(page)
            address = sync.source_uri_of(item)
            if _page_id(address) is not None:
                yield ListedItem(address, parse_iso_aware(item["modifiedTime"]))
        if not (cursor := found.next_cursor):
            return


async def _page(presenter_conn: Credential, page_id: str) -> dict[str, Any] | None:
    """The page as a person's own account reads it; None for no page id, and when the
    store answers it not found or refused, which it answers alike for a page this person
    may not open and one that is gone. A refused credential, a rate limit or a failure
    raises."""
    if not notion.valid_id(page_id):
        return None
    try:
        return await notion.page(presenter_conn, page_id)
    except notion.NotFound:
        return None
    except notion.CredentialRefused as e:
        if e.status != 403:
            raise
        return None


async def lookup(presenter_conn: Credential, address: str) -> bool:
    """Whether a person's own account opens the page at `address` now: the store answers
    it, out of the trash. A page it answers not found or refused is one they cannot open,
    gone or not (`_page`): it says nothing of the item itself. An address of no page
    answers False with no request."""
    page_id = _page_id(address)
    if page_id is None:
        return False
    page = await _page(presenter_conn, page_id)
    return page is not None and not page.get("in_trash")


def private_to_one(item: ListedItem) -> bool | None:
    """Whether only the one person who lists `item` may open it: unknown, since the store
    reports no page's sharing to a person's account."""
    return None


async def fetch(presenter_conn: Credential, address: str) -> NativeDocument:
    """The page at `address`, read through a person's own account and composed as the
    sync composes its copy (`kinds.notion.page_document`), unwritten. ValueError for an
    address of no page, before any request; the client's errors raise, a page this person
    cannot open as not found."""
    page_id = _page_id(address)
    if page_id is None:
        raise ValueError("not a page address")
    item = pages.page_item(await notion.page(presenter_conn, page_id))
    read = await pages.read_blocks(presenter_conn, page_id)
    uri = sync.source_uri_of(item)
    return kind.page_document(item, read.blocks, read.markdown, read.spans, uri=uri)


__all__ = [
    "EXPOSURE_PREVIEW_PAGES",
    "exposure",
    "fetch",
    "list_for",
    "lookup",
    "preview",
    "private_to_one",
]
