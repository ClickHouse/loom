"""The one path from a native kind's composed document (`kinds.NativeDocument`) into a sync
pass's write: `write_native`, called from the callback `source_sync.sync_item` runs after
its own checks.

A document with a turn map goes through `discussion_writes.write_item`, which runs the
namespace's speaker suppression before `source_sync.write_document`; one without goes to
`write_document` directly, whose content test holds a version a keep-out entry names.
Either way the kind's own tags travel as `kind_tags` and its upstream fields are stamped
by the write itself, so a native write adds nothing of its own past two checks of a kind
module's output.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from server.knowledge.app import discussion_writes, source_sync
from server.knowledge.domain import access_list, kinds, source_fields
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta
from server.knowledge.domain.sources import KnowledgeSource

Written = Literal["written", "refused:taken_or_excluded"]


def _iso(at: datetime | None) -> str:
    return at.isoformat() if at is not None else ""


def check(src: KnowledgeSource, doc: kinds.NativeDocument) -> None:
    """ValueError naming the tag when one of `doc.tags` is under none of the kind's
    `kind_tag_prefixes`, naming the key when one of `doc.metadata` is not a `source_` key,
    and when a participant of its turn map has a store id of another kind than the
    source's: such a participant gives no `uid:` key, so the person erasure would neither
    find nor keep out its turns."""
    spec = kinds.spec(src.kind)
    prefixes = spec.kind_tag_prefixes if spec is not None else ()
    for tag in doc.tags:
        if not tag.startswith(prefixes):
            raise ValueError(f"tag {tag!r} is under none of the {src.kind} kind's prefixes")
    for key in doc.metadata:
        if not key.startswith("source_"):
            raise ValueError(f"metadata key {key!r} is not a source_ key")
    for p in doc.turn_map.participants if doc.turn_map is not None else ():
        if p.store_id and p.store_kind != src.kind:
            raise ValueError(f"a participant's store id is not a {src.kind} id")


async def write_native(
    src: KnowledgeSource,
    doc: kinds.NativeDocument,
    *,
    extra_metadata: Mapping[str, Any] | None = None,
) -> Written:
    """Write `doc` at its address. Its creation time, author and item type ride the
    listing item the write stamps them from, so a turn map's author is read after the
    suppression; its status, its own `metadata` and `extra_metadata`, in that order, ride
    the metadata. `refused:taken_or_
    excluded` when another writer took the address, or the exclusion list came to name it,
    during the fetch. ValueError from `check`, before any write; the write's own errors
    (ChecksRequiredError, ValidationError, a store failure) go on to the caller."""
    check(src, doc)
    f = {
        "id": doc.item_id,
        "name": doc.title,
        "webViewLink": doc.link,
        "modifiedTime": doc.revision,
        "createdTime": _iso(doc.created_at),
        "author": doc.author,
        "item_type": doc.item_type,
    }
    metadata = (
        {k: v for k, v in kinds.stamp_metadata(doc).items() if k != source_fields.AUTHOR_KEY}
        | dict(doc.metadata)
        | dict(extra_metadata or {})
    )
    permissions = doc.access if doc.access is not None else access_list.UNREAD
    if doc.turn_map is not None:
        meta = ItemMeta(
            item_id=doc.item_id,
            address=doc.source_uri,
            item_type=doc.item_type,
            item_time=doc.modified_at,
            title=doc.title,
        )
        item = DiscussionItem(meta, doc.title, doc.text, doc.turn_map, metadata)
        written = await discussion_writes.write_item(
            src,
            f,
            item,
            ingested_format=doc.ingested_format,
            permissions=permissions,
            kind_tags=doc.tags,
        )
    else:
        written = await source_sync.write_document(
            src,
            f,
            doc.source_uri,
            doc.text,
            ingested_format=doc.ingested_format,
            extra_metadata=metadata,
            permissions=permissions,
            source_date=_iso(doc.modified_at) or None,
            kind_tags=doc.tags,
        )
    return "written" if written else "refused:taken_or_excluded"


__all__ = ["Written", "check", "write_native"]
