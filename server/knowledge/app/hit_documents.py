"""What a search hit carries of its document: the title, the link at its source, the
source's date, when the item was created and who wrote it, and for an imported copy where
the copy came from (`synced_from`).

One read of `loom.documents` for the page, at the addresses of the hits the search's
read gate already admitted, in the caller's org: a hit's own namespace and address, or
for a mirrored hit the mirror row that stores it. A chunk row holds no title, so the
vector statement reads none of this. A page with no hit reads nothing, and a hit whose
document row the read does not find keeps an empty title and no link or date. A search
whose caller serves no hit turns the read off (`SearchRequest.document_fields`). A
caller that serves its hits' use guidance and none of their fields reads the documents
of the hits that may be a worker's copy alone, for their sources' state (`source_states`).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from server.core.evidence import AuthorRef, clean_iso
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import copy_freshness, synced_from
from server.knowledge.app.synced_from import Hit
from server.knowledge.domain import media, rolling, source_fields
from server.knowledge.domain.discussion import discussion_kind, link_source_of
from server.knowledge.domain.sources import json_object
from server.knowledge.store import documents
from server.knowledge.store.documents import PageDocument
from server.observability import degradations

log = logging.getLogger(__name__)


def stored_at(hit: _SearchHit) -> tuple[str, str]:
    """The `(namespace, source_uri)` that stores the hit's document: a mirrored hit's
    mirror row, else the hit's own namespace and address."""
    return hit._stored_at or (hit.namespace, hit.source_uri)


async def page_rows(org: str, keys: Sequence[tuple[str, str]]) -> list[PageDocument]:
    """The live rows at the stored addresses `keys` that a reader may be served: a copy
    whose source passed the withhold bound, or a document of a native source withheld
    past its deletion bound, is not read."""
    return await documents.page_documents(org, await copy_freshness.kept_at(org, keys))


async def fill(org: str, hits: list[_SearchHit]) -> dict[tuple[str, str], PageDocument]:
    """Set `title`, `source_link`, `source_modified_at` and `created_at` on each of `hits`
    from its live document, the item's author as its `locator`'s (which
    `discussion_hits.attach_discussion` replaces with the authors of the passages a hit
    cites), then `synced_from` from the same rows, and whether it is a meeting or a chat
    (`_discussion_kind`, '' for a hit with no row), whether it may be a copy of a rolling
    source (`_rolling`, left None for a hit with no row), the recording source that gates
    its recording link (`_link_source`) and a machine transcript's transcriber
    (`_transcribed_by`). The stored link and date are served through
    `source_fields.served`: a link that is not https, or a text that is no time, is None;
    a creation time before 1971 is None too (`clean_iso`). Each row's metadata is parsed
    once for the page. A hit that a read leaves out, judged by the tags it carries (a copy
    whose source passed the withhold bound, a native source's withheld past its deletion
    bound), is removed from `hits` and its document is not read. Answers the rows read, by
    stored address (`stored_at`)."""
    if not hits:
        return {}
    # The legs left out what was withheld; a hit withheld since they ranked the page is
    # taken off it.
    held = await copy_freshness.withheld_for(org, [stored_at(h) for h in hits])
    hits[:] = [h for h in hits if not held.hides_address(*stored_at(h), tags=h.tags)]
    rows = await documents.page_documents(org, [stored_at(h) for h in hits])
    found = {(r["namespace"], r["source_uri"]): r for r in rows}
    metas = {key: json_object(row["metadata"]) for key, row in found.items()}
    for hit in hits:
        key = stored_at(hit)
        row = found.get(key)
        if row is None:
            hit._discussion_kind = ""
            continue
        meta = metas[key]
        hit._discussion_kind = discussion_kind(meta)
        hit._rolling = rolling.may_be_rolling_at(key[1], meta)
        hit._link_source = link_source_of(row["namespace"], meta)
        hit._transcribed_by = media.transcribed_by_of(row["format"], meta)
        hit.title = row["title"]
        hit.source_link, hit.source_modified_at = source_fields.served(
            row["source_link"], row["source_modified_at"]
        )
        hit.created_at = clean_iso(meta.get(source_fields.CREATED_KEY))
        _with_author(hit, meta.get(source_fields.AUTHOR_KEY))
    await synced_from.fill(
        org, hits, {key: (row["actor"], metas[key]) for key, row in found.items()}
    )
    return found


async def rolling_rows(org: str, keys: Sequence[tuple[str, str]]) -> dict[tuple[str, str], bool]:
    """Whether the live row at each stored address of `keys` may be a copy of a rolling
    source (`rolling.may_be_rolling_at`), for a reader that keeps text derived from it past
    its request; an address with no row read (`page_rows`) has no entry, which such a
    reader counts as rolling. A failed read raises."""
    rows = await page_rows(org, list(dict.fromkeys(keys)))
    return {
        (r["namespace"], r["source_uri"]): rolling.may_be_rolling_at(
            r["source_uri"], json_object(r["metadata"])
        )
        for r in rows
    }


async def any_rolling(org: str, hits: Sequence[_SearchHit]) -> bool:
    """Whether any of `hits` may be a copy of a rolling source: each hit's `_rolling`, read
    here once (`rolling_rows`) for a hit whose row no read gave yet; a hit whose row is
    not found counts as rolling. A failed read raises."""
    unread = [h for h in hits if h._rolling is None]
    if unread:
        found = await rolling_rows(org, [stored_at(h) for h in unread])
        for hit in unread:
            hit._rolling = found.get(stored_at(hit))
    return any(h._rolling is not False for h in hits)


def _with_author(hit: _SearchHit, author: object) -> None:
    """`hit`'s `locator` naming the item's author its document stores; unchanged when it
    stores none, or a value that is no name (`source_fields.stored_author`)."""
    if isinstance(author, str) and (who := source_fields.stored_author(author)):
        one = AuthorRef(name=who).model_dump()
        hit.locator = {**(hit.locator or {}), "authors": [one], "authors_total": 1}


async def source_states(org: str, hits: Sequence[Hit]) -> dict[tuple[str, str], str]:
    """Whether the source of each of `hits` that may be a worker's copy is syncing
    (`synced_from.source_states`), by the `(namespace, source_uri)` that stores the hit's
    document; a hit that can be no copy has no entry, and `hits` with none reads
    nothing. One read of `loom.documents` at the copies' addresses, then their sources'
    sync state. A copy whose source passed the withhold bound has no document read and
    answers ''. A read that fails answers '' for every copy and notes
    `knowledge: synced_at_unread`."""
    # With no document in hand each hit that may be a copy answers '': the addresses to read.
    unread = await synced_from.source_states(org, hits, {})
    if not unread:
        return unread
    try:
        rows = await page_rows(org, list(unread))
        found = {(r["namespace"], r["source_uri"]): r for r in rows}
        return await synced_from.source_states(org, hits, found)
    except Exception as e:  # noqa: BLE001 — the passage is the answer; its source reads unknown
        degradations.partial("knowledge", "synced_at_unread", e)
        log.warning("source state unread: %s", type(e).__name__)
        return unread


__all__ = ["any_rolling", "fill", "page_rows", "rolling_rows", "source_states", "stored_at"]
