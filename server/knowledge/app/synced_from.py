"""Where a search hit's copy came from (`synced_from`): for a hit of a document a
source's worker uploaded or an MCP worker source copied, the source, the document's
title, link and id at the host, when the copy was last checked and who uploaded it.

Two reads for the page of hits, each in the org and namespace that store the hit's
document, after the search's read gate admitted the hit: the documents of the imported
hits at a copy's address, then the sync state of the sources they name, one read per
namespace. An assigned source's copy is at an address `is_copy_address` accepts in the
hit's namespace and its state is under the source's name there; an MCP worker source's
copy is in the namespace's mirror at an address `is_resource_uri` accepts and its state
is under the mirror and the source's id. A page with no such hit reads nothing: an
imported document at any other address, one a source's own sync wrote or one a writer
declared, is no worker's copy.
"""

from __future__ import annotations

import logging
from typing import Any

from server.knowledge.api.models_knowledge import _SearchHit, _SyncedFrom
from server.knowledge.app.mcp_worker_live import display_link
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import is_copy_address
from server.knowledge.domain.mcp_identity import is_resource_uri, resource_address
from server.knowledge.domain.mcp_worker_source import copy_verified_at
from server.knowledge.domain.sources import json_object
from server.knowledge.store import sources as store
from server.observability import degradations

log = logging.getLogger(__name__)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _stored_at(hit: _SearchHit) -> tuple[str, str] | None:
    """Where the document of a hit that may be a worker's copy is stored: a mirrored
    hit's mirror row when its address is an MCP worker copy's, an assigned source's copy
    at the hit's own namespace and address, else None."""
    if hit.source_class != "imported":
        return None
    if hit._stored_at is not None:
        return hit._stored_at if is_resource_uri(hit._stored_at[1]) else None
    return (hit.namespace, hit.source_uri) if is_copy_address(hit.source_uri) else None


def _state_name(uri: str, meta: dict[str, Any]) -> str:
    """The name the copy's sync state is kept under in the copy's namespace: an MCP
    worker source's id in its mirror, an assigned source's name in its namespace."""
    if (address := resource_address(uri)) is not None:
        return address[0]
    return _text(meta.get("source_name"))


def _synced_at(uri: str, detail: dict[str, Any] | None) -> str:
    """When the copy at `uri` was last checked, from its source's sync state `detail`:
    for an MCP worker copy the owner's last confirmed access to that resource, for an
    assigned source's copy the source's last verified turn."""
    if detail is None:
        return ""
    if (address := resource_address(uri)) is not None:
        return copy_verified_at(detail, address[1])
    return schedule.turn_state(detail).verified_at


async def _states(org: str, names: dict[str, set[str]]) -> dict[tuple[str, str], dict[str, Any]]:
    """The sync state detail of each `(namespace, name)` that has one. A state that
    cannot be read leaves its sources out, so their copies read as never checked."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for namespace, wanted in names.items():
        try:
            states = await store.read_states(org, namespace, sorted(wanted))
        except Exception as e:  # noqa: BLE001 — the hit is the answer; its age is left empty
            degradations.partial("knowledge", "synced_at_unread", e)
            log.warning("knowledge.search sync state unread: %s", type(e).__name__)
            continue
        for name, state in states.items():
            found[namespace, name] = json_object(state["detail"])
    return found


async def fill(org: str, hits: list[_SearchHit]) -> None:
    """Set `synced_from` on each of `hits` that reads a copy a source's worker uploaded
    or an MCP worker source copied: a live document the sync wrote whose metadata names
    the host's document id. The stored link is served only when it passes the upload's
    own link rule."""
    imported = [(h, at) for h in hits if (at := _stored_at(h)) is not None]
    if not imported:
        return
    copies = {
        (row["namespace"], row["source_uri"]): (row["title"], json_object(row["metadata"]))
        for row in await store.uploaded_copies(org, [at for _h, at in imported])
    }
    copies = {at: copy for at, copy in copies.items() if _text(copy[1].get("source_document_id"))}
    if not copies:
        return
    names: dict[str, set[str]] = {}
    for (namespace, uri), (_title, meta) in copies.items():
        if name := _state_name(uri, meta):
            names.setdefault(namespace, set()).add(name)
    states = await _states(org, names)
    for hit, (namespace, uri) in imported:
        if (copy := copies.get((namespace, uri))) is None:
            continue
        title, meta = copy
        hit.synced_from = _SyncedFrom(
            name=_text(meta.get("source_name")),
            title=title,
            link=display_link(_text(meta.get("source_link"))) or "",
            document_id=_text(meta.get("source_document_id")),
            synced_at=_synced_at(uri, states.get((namespace, _state_name(uri, meta)))),
            uploaded_by=_text(meta.get("source_worker_subject")),
        )


__all__ = ["fill"]
