"""The evidence fields of a page of search hits (`server.core.evidence`) that its ranking,
its document rows and its lifecycle read give: what ordered each hit, when its item was
created, its source's grade, where its text sits in the document's default text, its
author when the item names one, and the read that opens its document.

Computed from what the page already read (`hit_documents.fill`, `lifecycle.read`): no
statement of its own, and nothing is refused. A value the reads do not give is null, and
a grade is read per request, so an admin's change shows on the next search.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from server.core.evidence import AuthorRef, clean_iso
from server.core.read_envelope import NextCall
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app.hit_documents import stored_at
from server.knowledge.domain import hit_range, source_fields
from server.knowledge.domain.lifecycle import LifecycleMap
from server.knowledge.domain.sources import json_object
from server.knowledge.store.documents import PageDocument


def ranked(hits: Sequence[_SearchHit], reranker: str, head: int) -> None:
    """`ranked_by` of each of `hits`, in relevance order: `rerank:<reranker>` on the first
    `head`, the ones the reranker ordered ('' when none did), `fusion` on every other."""
    by = f"rerank:{reranker}"
    for i, hit in enumerate(hits):
        hit.ranked_by = by if reranker and i < head else "fusion"


def default_next(hit: _SearchHit, known_as_of: datetime | None = None) -> NextCall:
    """The read of the hit's whole document; as it stood at `known_as_of` for a hit of a
    search about another time."""
    arguments: dict[str, str] = {"source_uri": hit.source_uri, "namespace": hit.namespace}
    if known_as_of is not None:
        arguments["known_as_of"] = known_as_of.isoformat()
    return NextCall(op="knowledge.get", arguments=arguments)


def fill(
    hits: Sequence[_SearchHit],
    documents: Mapping[tuple[str, str], PageDocument],
    lifecycles: LifecycleMap | None,
) -> None:
    """Set on each of `hits` what its document row in `documents` (by stored address) and
    `lifecycles` say: `created_at` from the row's `source_created_at`, `authority` from its
    source's card (`unrated` with no source, no card or no lifecycle read), `text_range`
    from the chunk's place (null with no row, whose hidden passages are unknown), the
    item's author as the passage's when `discussion` named none, and `next`. Run after
    `discussion_hits.attach_discussion`, on the whole chunk text before any cut."""
    for hit in hits:
        row = documents.get(stored_at(hit))
        meta = json_object(row["metadata"]) if row else {}
        hit.created_at = clean_iso(meta.get(source_fields.CREATED_KEY))
        name = hit.synced_from.name if hit.synced_from else ""
        if lifecycles is not None and name:
            hit.authority = lifecycles.authority(hit.namespace, name)
        hit.text_range = (
            hit_range.text_range(
                hit._char_start,
                hit.content,
                hit._line_start,
                row["hidden_json"],
                row["hidden_visible"],
            )
            if row
            else None
        )
        author = meta.get(source_fields.AUTHOR_KEY)
        if isinstance(author, str) and not (hit.locator or {}).get("authors"):
            if who := source_fields.stored_author(author):
                one = AuthorRef(name=who).model_dump()
                hit.locator = {**(hit.locator or {}), "authors": [one], "authors_total": 1}
        hit.next = default_next(hit)


__all__ = ["default_next", "fill", "ranked"]
