"""The audience label of each memory hit an answer serves (`server.auth.audience_label`).

Only the ops that serve memory hits label them: `memory.search`, `memory.ask` and the
memory section of `search.query`. A search run inside another read (a fallback pass, an
ask pool, a pack, a write path's duplicate check) serves no hit, so it makes no lookup.
A parked page keeps no label (`search_pages._DERIVED`): the request that serves the page
labels it, from its own label scope, whether or not its search built one.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence

from server.auth import audience_label
from server.core import label_scope, naming
from server.core.error_summary import error_summary
from server.core.ifc import UNKNOWN
from server.core.logging_config import log_value
from server.memory.api.models_search import _MemorySearchHit
from server.observability import degradations

log = logging.getLogger(__name__)


async def label_memory_hits(org: str, namespace: str, hits: Sequence[_MemorySearchHit]) -> None:
    """Set each of `hits`' `audience_label` from the namespace it is stored in (the hit's own
    on a search over several, else `namespace`, the addressed one), read from the request's
    label lookups, with one more lookup for those none holds. A memory search reads a
    namespace's derived shadow under the namespace's name, so a hit reads the shadow's
    label, the narrower, whenever the request may read that shadow (`_homes`), whichever of
    the two holds its row. A row kept for one user reads `personal`, and a hit whose leg
    read no user of its row (a summary, a record, an observation) reads `unknown`, since it
    may be one user's."""
    users = [_row_user(h) for h in hits]
    stored = {
        h.namespace or namespace for h, user in zip(hits, users, strict=True) if user is not None
    }
    homes = await _homes(org, stored) if stored else {}
    labels = await audience_label.audience_labels(org, set(homes.values())) if homes else {}
    for h, user in zip(hits, users, strict=True):
        home = homes.get(h.namespace or namespace)
        h.audience_label = (
            UNKNOWN
            if user is None or home is None
            else audience_label.row_label(labels[home], user)
        )


async def _homes(org: str, stored: Collection[str]) -> dict[str, str]:
    """The namespace to label a row served under each of `stored` by: its derived shadow
    when the request's label scope reads a row of that shadow, the caller's own rows of it
    included, else the namespace itself. The request keeps each scope it built
    (`label_scope.scope`), so a search over the same namespaces pays nothing here, and a
    page served from parked hits, which builds none, reads it. Empty when the scope cannot
    be read: every hit then reads `unknown`."""
    try:
        scope = await label_scope.scope(org, stored)
    except Exception as e:  # noqa: BLE001 — an unread scope labels the hits unknown and never fails the read
        log.warning("label scope in %s not read: %s", log_value(org), error_summary(e))
        degradations.partial("audience_label", "labels_unknown", error_summary(e))
        return {}
    shadows = set(label_scope.reads_shadows(scope, stored, table="loom.memory"))
    return {ns: shadow if (shadow := naming.shadow_of(ns)) in shadows else ns for ns in stored}


def _row_user(hit: _MemorySearchHit) -> str | None:
    """The user the hit's row is kept for: its identity's as the leg read it, else the
    wire's `user_id` a point-read filled; None when neither was read."""
    if hit._row_identity is not None:
        return hit._row_identity[1]
    return hit.user_id or None


__all__ = ["label_memory_hits"]
