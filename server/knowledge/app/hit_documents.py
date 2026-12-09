"""What a search hit carries of its document: the title, the link at its source and the
source's date, and for an imported copy where the copy came from (`synced_from`).

One read of `loom.documents` for the page, at the addresses of the hits the search's
read gate already admitted, in the caller's org: a hit's own namespace and address, or
for a mirrored hit the mirror row that stores it. A chunk row holds no title, so the
vector statement reads none of this. A page with no hit reads nothing, and a hit whose
document row the read does not find keeps an empty title and no link or date. A search
whose caller serves no hit turns the read off (`SearchRequest.document_fields`).
"""

from __future__ import annotations

from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import copy_freshness, synced_from
from server.knowledge.domain import source_fields
from server.knowledge.domain.assigned_source import is_copy_address
from server.knowledge.store import documents


def _stored_at(hit: _SearchHit) -> tuple[str, str]:
    """The `(namespace, source_uri)` that stores the hit's document: a mirrored hit's
    mirror row, else the hit's own namespace and address."""
    return hit._stored_at or (hit.namespace, hit.source_uri)


async def fill(org: str, hits: list[_SearchHit]) -> None:
    """Set `title`, `source_link` and `source_modified_at` on each of `hits` from its
    live document, then `synced_from` from the same rows. The stored link and date are
    served through `source_fields.served`: a link that is not https, or a text that is
    no time, is None. A hit of a copy whose source passed the withhold bound is removed
    from `hits` and its document is not read."""
    if not hits:
        return
    # The legs left out the sources past the bound; a hit whose source passed it since
    # they ranked the page is taken off it.
    copies = sorted({ns for ns, uri in map(_stored_at, hits) if is_copy_address(uri)})
    held = await copy_freshness.withheld(org, copies)
    hits[:] = [h for h in hits if not held.hides(*_stored_at(h))]
    rows = await documents.page_documents(org, [_stored_at(h) for h in hits])
    found = {(r["namespace"], r["source_uri"]): r for r in rows}
    for hit in hits:
        row = found.get(_stored_at(hit))
        if row is None:
            continue
        hit.title = row["title"]
        hit.source_link, hit.source_modified_at = source_fields.served(
            row["source_link"], row["source_modified_at"]
        )
    await synced_from.fill(org, hits, found)


__all__ = ["fill"]
