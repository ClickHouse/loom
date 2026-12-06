"""Where a search hit's copy came from (`synced_from`): for a hit of a document a
source's worker uploaded, the source, the document's title, link and id at the host, when
the source was last checked and who uploaded the copy.

Two reads for the page of hits, each in the hit's own org and namespace, after the
search's read gate admitted the hit: the documents of the imported hits at a copy's
address (`is_copy_address`), then the sync state of the sources they name, one read per
namespace. A page with no such hit reads nothing: an imported document at any other
address, one a source's own sync wrote or one a writer declared, is no worker's copy.
"""

from __future__ import annotations

import logging
from typing import Any

from server.knowledge.api.models_knowledge import _SearchHit, _SyncedFrom
from server.knowledge.app.mcp_worker_live import display_link
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import is_copy_address
from server.knowledge.domain.sources import json_object
from server.knowledge.store import sources as store
from server.observability import degradations

log = logging.getLogger(__name__)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


async def _verified(org: str, names: dict[str, set[str]]) -> dict[tuple[str, str], str]:
    """`verified_at` of each `(namespace, source name)` whose state holds one. A state
    that cannot be read leaves its sources out, so their copies read as never checked."""
    found: dict[tuple[str, str], str] = {}
    for namespace, wanted in names.items():
        try:
            states = await store.read_states(org, namespace, sorted(wanted))
        except Exception as e:  # noqa: BLE001 — the hit is the answer; its age is left empty
            degradations.partial("knowledge", "synced_at_unread", e)
            log.warning("knowledge.search sync state unread: %s", type(e).__name__)
            continue
        for name, state in states.items():
            found[namespace, name] = schedule.turn_state(json_object(state["detail"])).verified_at
    return found


async def fill(org: str, hits: list[_SearchHit]) -> None:
    """Set `synced_from` on each of `hits` that reads a copy a source's worker uploaded:
    a live document the sync wrote whose metadata names the host's document id. The
    stored link is served only when it passes the upload's own link rule."""
    imported = [h for h in hits if h.source_class == "imported" and is_copy_address(h.source_uri)]
    if not imported:
        return
    copies = {
        (row["namespace"], row["source_uri"]): (row["title"], json_object(row["metadata"]))
        for row in await store.uploaded_copies(org, [(h.namespace, h.source_uri) for h in imported])
    }
    copies = {at: copy for at, copy in copies.items() if _text(copy[1].get("source_document_id"))}
    if not copies:
        return
    names: dict[str, set[str]] = {}
    for (namespace, _uri), (_title, meta) in copies.items():
        if name := _text(meta.get("source_name")):
            names.setdefault(namespace, set()).add(name)
    verified = await _verified(org, names)
    for hit in imported:
        if (copy := copies.get((hit.namespace, hit.source_uri))) is None:
            continue
        title, meta = copy
        name = _text(meta.get("source_name"))
        hit.synced_from = _SyncedFrom(
            name=name,
            title=title,
            link=display_link(_text(meta.get("source_link"))) or "",
            document_id=_text(meta.get("source_document_id")),
            synced_at=verified.get((hit.namespace, name), ""),
            uploaded_by=_text(meta.get("source_worker_subject")),
        )


__all__ = ["fill"]
