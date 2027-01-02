"""The spend line of a catalogue card (`CatalogCard.cost_30d`), shown to namespace admins:
the source's embedding and model-call dollars over the window, summed from the ledger rows
booked to it. A namespace admin reads the rows of the source's namespace alone; the spend on
a mirrored source's copies sits in its mirror's private rows, which no card reads, since
those rows follow items a namespace admin may not be admitted to. For the same reason the
card of a per-item source counts none of the rows of its work on its items booked in the
namespace: what mining, a re-derivation or its source worker's calls of a turn spent
(`source_names.ITEM_WORK_OPERATIONS`)."""

from __future__ import annotations

from collections.abc import Sequence

from server.knowledge.api.models_catalog import CostView
from server.knowledge.app.source_names import ITEM_WORK_OPERATIONS, spend_marked
from server.knowledge.domain.catalog_card import Viewer
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.observability import degradations


async def cost_views(
    viewer: Viewer, org: str, namespace: str, sources: Sequence[KnowledgeSource], *, op: str
) -> dict[str, CostView] | None:
    """{source id: its spend} of `namespace`'s `sources` for an admin, {} for anyone else,
    who reads none. A per-item source's line leaves out the rows of its work on its items
    (`source_names.spend_marked`). None when the ledger did not answer, noted `cost_unread`
    on `op`: the line reads null, never a partial figure."""
    if not viewer.admin or not sources:
        return {}
    try:
        home = await catalog_store.source_costs(
            org,
            namespace,
            [s.source_id for s in sources],
            per_item=[s.source_id for s in sources if spend_marked(s)],
            item_work=ITEM_WORK_OPERATIONS,
        )
    except Exception as e:  # noqa: BLE001 — the spend line must not fail the catalogue
        degradations.partial(op, "cost_unread", type(e).__name__)
        return None
    out: dict[str, CostView] = {}
    for src in sources:
        embedding, extraction = home.get(src.source_id, (0.0, 0.0))
        out[src.source_id] = CostView(
            embedding_usd=round(embedding, 6),
            extraction_usd=round(extraction, 6),
            includes_mirrors=src.access == NAMESPACE_ACCESS,
        )
    return out
