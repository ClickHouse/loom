"""The read that completes an answer's verified citations once it ends: the live rows of
the documents whose read carried no title, link or date, one read per answer.

A row is read only at an address a verified receipt named, inside the answer's set, whose
namespaces are never mirrors, so no mirror row is read. Its title and tags are masked under
its item for the request, as a search hit's are (`field_masking.mask_texts`). A failed
read, of the rows or of the field classes, leaves the fields as the receipts gave them
and notes the degradation: the answer and its verification never depend on it.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from server.assistant.api.models import AssistantCitation
from server.assistant.domain.citation_fields import row_fields
from server.knowledge.app import field_masking, hit_documents
from server.observability import degradations

log = logging.getLogger(__name__)


async def live_rows(
    org: str, namespaces: Sequence[str], refs: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], dict[str, Any]]:
    """`row_fields` of the live documents at `refs`, each `(namespace, source_uri)`, in
    one read: a ref outside `namespaces` is never read. Each row's title and tags are
    masked under its item first. A failed read, or field classes that cannot be read,
    answers {} and notes `assistant: citation_rows_unread`."""
    wanted = sorted({(ns, uri) for ns, uri in refs if uri and ns in namespaces})
    if not wanted:
        return {}
    try:
        rows = await hit_documents.page_rows(org, wanted)
        keys = [(row["namespace"], row["source_uri"]) for row in rows]
        texts = [(str(row.get("title") or ""), *(row.get("tags") or ())) for row in rows]
        masked = await field_masking.mask_texts(org, list(zip(keys, texts, strict=True)), "search")
    except Exception as e:  # noqa: BLE001 — a citation keeps the fields its read gave it
        degradations.partial("assistant", "citation_rows_unread", e)
        log.warning("citation rows unread: %s", type(e).__name__)
        return {}
    return {
        key: row_fields({**row, "title": title, "tags": tags})
        for key, row, (title, *tags) in zip(keys, rows, masked, strict=True)
    }


async def fill(org: str, namespaces: Sequence[str], citations: Sequence[AssistantCitation]) -> None:
    """Complete `citations` in place: a verified document citation whose read carried no
    title, link or date takes the ones its live row holds, in the namespace it was read
    in among `namespaces`, the answer's set, home first (home when it names none)."""
    home = namespaces[0]
    lacking = [
        c
        for c in citations
        if c.kind == "doc"
        and c.verified
        and not (c.title or c.link or c.modified_at or c.created_at)
    ]
    rows = await live_rows(org, namespaces, [(c.namespace or home, c.ref) for c in lacking])
    for c in lacking:
        for key, value in rows.get((c.namespace or home, c.ref), {}).items():
            if value and not getattr(c, key):
                setattr(c, key, value)


__all__ = ["fill", "live_rows"]
